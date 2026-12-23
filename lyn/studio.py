"""Lyn Studio at `/_lyn/studio` (development only; auto-enabled by `lynpy serve`).

The page is lyn/devui/studio.html, the same file in every Lyn port; this module serves it and answers its API, the
contract in docs/studio-api.md: Overview (summary, .env with the middle of secrets hidden, cache), Routes & RPC
(pages, endpoints, server functions, microservices, RPC playground), the component graph, Auth & Middleware
(impersonation, route matrix, global stack, built-ins), Database (tables, guarded SQL Runner, migrations, queue),
UI & Generator (UI kit, online explorer, CRUD generator, bundle export/install), the request & SQL profiler and
`lynpy check` diagnostics.

Guards (never weaker than lyn-php's): the Host must be a loopback name, an IP or an allowed name (DNS rebinding);
other sites are refused (Sec-Fetch-Site, Origin); only a loopback peer reached directly (no reverse proxy headers),
or an explicit guard that returns True, gets in. Every API call carries `X-Lyn-Studio: 1` (stricter than the
contract, which asks it only of calls that change something), and every mutation is a same-origin POST.

Differences from the contract, all stricter: `Origin: null` is refused; a refused request (wrong Host, another
site, a stranger) gets `404 Not Found`, as if there were no Studio, instead of a 403 with the reason (H-01; the
reason is logged); and the remote demo page (`ui/remote/demo`) is sandboxed (CSP `sandbox`), so code from GitHub
runs in an opaque origin.
"""

from __future__ import annotations

import datetime as _dt
import decimal
import html
import ipaddress
import json
import logging
import math
import os
import re
import threading
import time
import uuid
from typing import Any, Callable
from urllib.parse import quote, quote_plus, urlsplit

from . import _masking
from ._masking import is_secret_name, message
from .activity_store import ActivityStore
from ._sql_columns import UNKNOWN, placeholders
from .db import QueryLog
from ._net import host_name, is_local_visitor, is_loopback, remote_header
from .env import MASK, Env
from .http.request import Request
from .http.response import Response
from .port_info import read_ui_file

SECRET_COLUMN_RE = re.compile(r"passw|secret|token|api_?key|salt|otp", re.IGNORECASE)
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
ENV_PREFIXES = ("LYN_", "PYTHON", "FLASK_", "DJANGO_", "FASTAPI_", "UVICORN_", "PORT", "HOST")
HOSTS_ENV = "LYN_STUDIO_HOSTS"
HEADER = "x-lyn-studio"
PREFIX = "/_lyn/studio"
log = logging.getLogger("lyn.studio")


def _now_hms() -> str:
    return _dt.datetime.now().strftime("%H:%M:%S")


# JavaScript reads a bigger integer as another one
_MAX_SAFE_INTEGER = 2**53 - 1


def json_safe(value: Any, depth: int = 0) -> Any:
    """A value JSON can carry and the page can show: bytes as their size, dates, decimals, integers beyond 2^53 and
    infinities as text, deep or long values cut."""
    if depth > 6:
        return "…"
    if isinstance(value, int) and not isinstance(value, bool) and abs(value) > _MAX_SAFE_INTEGER:
        return str(value)
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value if len(value) <= 1024 else value[:1024] + "…"
    if isinstance(value, (bytes, bytearray, memoryview)):
        return f"({len(bytes(value))} bytes)"
    if isinstance(value, (_dt.date, _dt.time, decimal.Decimal, uuid.UUID)):
        return str(value)
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for i, (k, v) in enumerate(value.items()):
            if i >= 100:
                out["…"] = f"({len(value) - 100} more)"
                break
            out[str(k)] = json_safe(v, depth + 1)
        return out
    if isinstance(value, (list, tuple, set)):
        items = list(value)
        return [json_safe(v, depth + 1) for v in items[:100]] + ([f"({len(items) - 100} more)"] if len(items) > 100 else [])
    return type(value).__name__


def shown_row(row: dict[str, Any]) -> dict[str, Any]:
    """A database row for Studio: secrets in it (password hashes, tokens) are hidden, it shows data, not credentials."""
    return {k: (MASK if v is not None and SECRET_COLUMN_RE.search(str(k)) else json_safe(v)) for k, v in row.items()}


# --- The request & SQL profiler -----------------------------------------------------------------------------------


class RequestProfiler:
    """The last requests, in this process's memory: params, headers, route, user, response, SQL with timings.

    Sensitive headers (Cookie, Authorization, ...) and values under sensitive keys (password, token, ...) are
    redacted before they are kept, in the address as well as in the body; so are SQL bindings that go to a sensitive
    column, look like a password hash, or repeat a value redacted from the request. Of a body without keys to go by
    (text, a JSON body that was cut off) only the size is kept.
    """

    MAX_ENTRIES = 80
    MAX_SQL = 100_000
    # The fields of a page, and what a JSON text that can't be parsed says
    _FIELD_RE = re.compile(r'''(?P<before>\bname="(?P<name>[^"<>]*)"[^<>]*?\s(?:value|content)=")[^"]+''')
    _FIELD_AFTER_RE = re.compile(r'''(?P<before>\s(?:value|content)=")[^"<>]*(?P<after>"[^<>]*?\sname="(?P<name>[^"<>]*)")''')
    _JSON_VALUE_RE = re.compile(r'''(?P<before>"(?P<name>[^"\\]*(?:\\.[^"\\]*)*)"\s*:\s*)(?:"[^"\\]*(?:\\.[^"\\]*)*"?|[^\s,}\]"\[{]+)''', re.DOTALL)
    _JSON_LIST_RE = re.compile(r'''"(?P<name>[^"\\]*(?:\\.[^"\\]*)*)"\s*:\s*[\[{]''', re.DOTALL)

    def __init__(self) -> None:
        self._entries: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._last_compile: dict[str, Any] | None = None

    # (kept for code that called the old, smaller profiler)
    def record(self, *, method: str, path: str, status: int, duration_ms: float) -> None:
        req = Request.build(method=method, path=path)
        self.record_request(req, None, duration_ms, status=status)

    def record_request(
        self,
        req: Request,
        res: Response | None,
        duration_ms: float,
        *,
        status: int | None = None,
        queries: list[dict[str, Any]] | None = None,
        route: dict[str, Any] | None = None,
        error: str | None = None,
        user: Any = None,
        impersonating: bool = False,
        param_names: Callable[[str], list[str] | None] | None = None,
    ) -> None:
        secrets_seen: set[str] = set()
        route = json_safe(route) or {}
        self._collect(dict(req.query), secrets_seen)
        self._collect(route.get("params"), secrets_seen)
        path = self._scrub(req.path, secrets_seen)
        status = int(res.status if res is not None else (status or 500))
        body = self._body(req, secrets_seen)
        rpc = None
        if isinstance(body, dict) and ("fn" in body or "batch" in body):
            body = self._redact_rpc(body, secrets_seen, param_names)
            rpc = body
        queries = queries if queries is not None else QueryLog()
        total_sql = queries.total_ms if isinstance(queries, QueryLog) else sum(float(q.get("durationMs") or 0) for q in queries)
        res_headers = self._redact_headers(dict(res.headers), secrets_seen) if res is not None else {}
        size = 0
        preview: Any = None
        if res is not None and not getattr(res, "is_stream", False):
            raw = res.body_bytes
            size = len(raw)
            preview = self._preview(raw, res.headers.get("content-type", ""), secrets_seen)
        entry = {
            "id": os.urandom(4).hex(),
            "time": _now_hms(),
            "timestamp": time.time(),
            "method": req.method,
            "uri": path + ("?" + self._scrub(_masking.fields(req.query_string), secrets_seen) if req.query_string else ""),
            "path": path,
            "ip": req.remote_ip,
            "status": status,
            "durationMs": round(float(duration_ms), 2),
            "memoryMb": _peak_memory_mb(),
            "route": {**route, "params": self._sanitize(route.get("params") or {})} if route else None,
            "params": {
                "query": self._sanitize(dict(req.query)),
                "route": self._sanitize(route.get("params") or {}),
                "body": body,
                "rpc": rpc,
            },
            "headers": self._redact_headers(dict(req.headers), secrets_seen),
            "context": {"user": self._user_summary(user), "isImpersonating": bool(impersonating), "values": {}},
            "response": {"status": status, "size": size, "headers": res_headers, "preview": preview},
            "queryCount": queries.total if isinstance(queries, QueryLog) else len(queries),
            "totalSqlMs": round(total_sql, 2),
            "queries": [self._redact_query(q, secrets_seen) for q in queries[: QueryLog.KEPT]],
            "error": message(self._scrub(error, secrets_seen)) if error else error,
        }
        with self._lock:
            self._entries.insert(0, entry)
            del self._entries[self.MAX_ENTRIES :]

    def entries(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._entries)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def record_compile(self, duration_ms: float, compiled_files: int, total_files: int) -> None:
        self._last_compile = {
            "durationMs": round(float(duration_ms), 2),
            "compiledFiles": int(compiled_files),
            "totalFiles": int(total_files),
            "time": _now_hms(),
            "timestamp": time.time(),
        }

    def last_compile(self) -> dict[str, Any] | None:
        return self._last_compile

    # -- redaction --

    @classmethod
    def _sanitize(cls, value: Any, depth: int = 0) -> Any:
        if depth > 6:
            return "…"
        if isinstance(value, dict):
            out: dict[str, Any] = {}
            for i, (k, v) in enumerate(value.items()):
                if i >= 100:
                    out["…"] = f"({len(value) - 100} more)"
                    break
                out[str(k)] = MASK if is_secret_name(str(k)) else cls._sanitize(v, depth + 1)
            return out
        if isinstance(value, (list, tuple)):
            return [cls._sanitize(v, depth + 1) for v in list(value)[:100]]
        return json_safe(_masking.field(value) if isinstance(value, str) else value, depth)

    @classmethod
    def _collect(cls, value: Any, found: set[str], key: str | None = None, depth: int = 0) -> None:
        if depth > 6:
            return
        if isinstance(value, dict):
            for k, v in value.items():
                cls._collect(v, found, key if key is not None and is_secret_name(key) else str(k), depth + 1)
        elif isinstance(value, (list, tuple)):
            for v in value:
                cls._collect(v, found, key, depth + 1)
        elif key is not None and is_secret_name(key) and value and isinstance(value, (str, int, float)):
            # (a number too: SQL binds it, and an answer repeats it)
            found.add(str(value))

    def _body(self, req: Request, found: set[str]) -> Any:
        raw = req.body or b""
        if not raw.strip():
            return None
        ctype = req.header("content-type").lower()
        text = raw.decode("utf-8", "replace")
        if "json" in ctype or text.lstrip().startswith(("{", "[")):
            try:
                data = json.loads(text)
            except (ValueError, RecursionError):
                data = None
            if isinstance(data, (dict, list)):
                self._collect(data, found)
                return self._sanitize(data)
            ctype = ("application/json" if data is not None else "malformed JSON") if "json" in ctype else ctype
        if "application/x-www-form-urlencoded" in ctype:
            from urllib.parse import parse_qsl

            form = dict(parse_qsl(text, keep_blank_values=True))
            self._collect(form, found)
            return self._sanitize(form)
        # Nothing here says which part of it is a password
        kind = "multipart" if "multipart/form-data" in ctype else ctype.split(";")[0].strip()
        return f"({kind or 'untyped'} body, {len(raw)} bytes)"

    def _redact_rpc(self, payload: dict[str, Any], found: set[str], names_of: Any) -> dict[str, Any]:
        if isinstance(payload.get("batch"), list):
            payload["batch"] = [self._redact_rpc(c, found, names_of) if isinstance(c, dict) else c for c in payload["batch"]]
            return payload
        fn, args = payload.get("fn"), payload.get("args")
        if not isinstance(fn, str):
            return payload
        names = names_of(fn) if names_of is not None else None
        if isinstance(args, list):
            for i, value in enumerate(args):
                # A function that isn't known can't be matched by name: keep nothing that could be a secret
                name = None if names is None else (names[i] if i < len(names) else (names[-1] if names else None))
                if (names is None and value is not None) or (name is not None and is_secret_name(name)):
                    self._collect({"secret": value}, found)
                    args[i] = MASK
        elif isinstance(args, dict):
            for k, v in list(args.items()):
                if is_secret_name(k):
                    args[k] = MASK
        return payload

    @classmethod
    def _redact_headers(cls, headers: dict[str, str], found: set[str]) -> dict[str, str]:
        return {k: cls._scrub(_masking.header(k, v), found) for k, v in headers.items()}

    @staticmethod
    def _scrub(text: str, found: set[str]) -> str:
        """`text` without the secrets seen in the request (not ones too short to be told from ordinary text), as they are and as
        an address, JSON or a page writes them, and without the passwords in addresses."""
        forms: set[str] = set()
        for secret in found:
            if len(secret) >= 4:
                forms.update((secret, quote(secret, safe=""), quote_plus(secret), json.dumps(secret)[1:-1], json.dumps(secret, ensure_ascii=False)[1:-1], html.escape(secret)))
        for form in sorted(forms, key=len, reverse=True):
            text = text.replace(form, MASK)
        return _masking.addresses(text)

    @classmethod
    def _scrub_value(cls, value: Any, found: set[str]) -> Any:
        if isinstance(value, str):
            return _masking.field(_masking.tokens(cls._scrub(value, found)))
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return MASK if len(str(value)) >= 4 and str(value) in found else value
        if isinstance(value, dict):
            return {cls._scrub(k, found): cls._scrub_value(v, found) for k, v in value.items()}
        return [cls._scrub_value(v, found) for v in value] if isinstance(value, list) else value

    def _redact_query(self, q: dict[str, Any], found: set[str]) -> dict[str, Any]:
        sql = str(q.get("sql") or "")
        bindings = list(q.get("bindings") or [])
        hidden: dict[int, bool] = {}  # (thousands of values can have the same columns)
        out = []
        for value, place in zip(bindings, placeholders(sql, len(bindings))):
            columns = place.columns
            if id(columns) not in hidden:
                hidden[id(columns)] = any(is_secret_name(c) for c in columns)
            sensitive = hidden[id(columns)]
            if not sensitive and isinstance(value, (str, bytes, bytearray, memoryview)):
                # The column isn't known: keep nothing that could be a secret
                sensitive = UNKNOWN in columns or (isinstance(value, str) and (self._was_seen(value, found) or _masking.tokens(value) != value or _masking.holds_secret(value)))
            elif not sensitive and isinstance(value, (int, float)):
                sensitive = str(value) in found
            out.append(MASK if sensitive else json_safe(value))
        shown = _masking.secrets(self._scrub(sql, found), sql=True)
        if len(shown) > self.MAX_SQL:
            shown = f"{shown[: self.MAX_SQL]}… (cut at {self.MAX_SQL:,} characters)"
        return {**q, "sql": shown, "bindings": out}

    @staticmethod
    def _was_seen(value: str, found: set[str]) -> bool:
        # (of a long one only the start was recorded)
        return value in found or (len(value) == QueryLog.LONGEST_VALUE and any(s.startswith(value) for s in found))

    @classmethod
    def _preview(cls, raw: bytes, ctype: str, found: set[str]) -> Any:
        if not raw:
            return None
        text = raw.decode("utf-8", "replace")
        is_json = "json" in ctype.lower()
        if is_json or text.lstrip()[:1] in ("{", "["):
            try:
                return cls._scrub_value(cls._sanitize(json.loads(text)), found)
            except (ValueError, RecursionError):
                if is_json:
                    return f"(malformed JSON, {len(raw)} bytes)"  # nothing in it can be masked by name
        text = cls._scrub(text, found)  # before the cut, which could leave half a secret
        text = cls._redact_text(text[:8192])
        return text if len(text) <= 512 else text[:512] + "…"

    @classmethod
    def _redact_text(cls, text: str) -> str:
        """A text that isn't parsed, without the values of secret names: JSON that breaks off, a form or a query, the fields and
        metas of a page; and without tokens and password hashes."""

        def hide(m: re.Match[str]) -> str:
            return m["before"] + MASK + (m.groupdict().get("after") or "") if is_secret_name(html.unescape(m["name"])) else m[0]

        text = cls._JSON_VALUE_RE.sub(hide, text)
        for opened in cls._JSON_LIST_RE.finditer(text):
            if opened["name"] == "args" or is_secret_name(opened["name"]):  # where it ends isn't known, and arguments go by position
                text = text[: opened.end()] + MASK
                break
        text = cls._FIELD_AFTER_RE.sub(hide, cls._FIELD_RE.sub(hide, text))
        return _masking.tokens(_masking.fields(text))

    @staticmethod
    def _user_summary(user: Any) -> dict[str, Any] | None:
        if not isinstance(user, dict):
            return None
        user = with_id(user)
        return {k: json_safe(user[k]) for k in ("id", "name", "fullName", "email", "role", "status") if k in user}


def with_id(user: dict[str, Any]) -> dict[str, Any]:
    """A user with its key as `id`, whatever the table calls it (Auth.configure(id_column=...)): Studio's page finds the
    account in its list by it, and impersonation/start takes it."""
    from .auth import Auth

    return {**user, "id": "?" if Auth.id_of(user) is None else Auth.id_of(user)}


def _peak_memory_mb() -> float | None:
    try:
        import resource
        import sys

        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return round(peak / (1048576 if sys.platform == "darwin" else 1024), 2)
    except Exception:
        return None


# --- Studio ---------------------------------------------------------------------------------------------------------


class StudioError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def _err(message: str, status: int, headers: dict[str, str] | None = None) -> Response:
    return Response.json({"error": message}, status=status, headers={"cache-control": "no-store", **(headers or {})})


def _is_ip(name: str) -> bool:
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        return False


def _origin_host(origin: str) -> str | None:
    try:
        parts = urlsplit(origin)
        if not parts.hostname:
            return None
        port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
    except ValueError:
        return None
    host = parts.hostname.lower()
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def _normalize_host(host: str, origin: str) -> str:
    if re.search(r":\d+$", host) and not host.startswith("["):
        return host
    if host.startswith("[") and re.search(r"\]:\d+$", host):
        return host
    scheme = urlsplit(origin).scheme.lower()
    return f"{host}:{443 if scheme == 'https' else 80}"


class Studio:
    def __init__(
        self,
        project: Any,
        profiler: RequestProfiler,
        *,
        guard: Callable[[Request], Any] | None = None,
        allowed_hosts: list[str] | tuple[str, ...] = (),
    ) -> None:
        self._project = project
        self._profiler = profiler
        self.guard = guard
        self.allowed_hosts = [str(h) for h in allowed_hosts]

    # -- guards --

    def _allowed_host_names(self) -> list[str]:
        names: list[str] = []
        raw: list[str] = [*self.allowed_hosts, *self._project.config.studio_hosts]
        for listed in (Env.get(HOSTS_ENV), os.environ.get(HOSTS_ENV)):
            if isinstance(listed, str):
                raw.extend(listed.split(","))
        for h in raw:
            name = host_name(h) if str(h).strip() else None
            if name and name not in names:
                names.append(name)
        return names

    def _host_error(self, req: Request) -> Response | None:
        allowed = self._allowed_host_names()
        if self.guard is not None and not allowed:
            return None
        raw = req.header("host")
        if not raw.strip():
            return None  # every browser sends Host, so a request without one isn't a rebinding page
        name = host_name(raw)
        if name is not None and name in allowed:
            return None
        if name is not None and self.guard is None and (name in LOOPBACK_HOSTS or name.endswith(".localhost") or _is_ip(name)):
            return None
        shown = name or raw.strip()
        return _err(
            f"Lyn Studio doesn't answer to the host name '{shown}': only to localhost, *.localhost, IP addresses and the "
            "names you allow, so that a page on another site can't reach it through DNS rebinding. To open Studio at "
            f"this name, add {HOSTS_ENV}={shown} to .env (or \"studio_hosts\" in lyn.json).",
            403,
        )

    @staticmethod
    def _cross_origin_error(req: Request) -> Response | None:
        origin = req.header("origin").strip()
        if not origin:
            return None
        if origin == "null":
            # An opaque origin (a sandboxed frame such as the remote demo, a file: page): stricter than the contract,
            # which lets it through
            return _err("Requests from an opaque origin (Origin: null) are not allowed", 403)
        host = req.header("host").strip().lower()
        origin_host = _origin_host(origin)
        if origin_host is None or not host or origin_host != _normalize_host(host, origin):
            return _err("Cross-origin requests to Lyn Studio are not allowed", 403)
        return None

    def refusal(self, req: Request) -> Response | None:
        """Why a request to Studio (or the hot reloader) is refused, as the contract words it (403): a Host DNS
        rebinding could use, another site (Sec-Fetch-Site: cross-site, or an Origin that isn't this host), or a peer
        that isn't this machine. None when it may come in."""
        refused = self._host_error(req)
        if refused is not None:
            return refused
        if req.header("sec-fetch-site").strip().lower() not in ("", "same-origin", "same-site", "none"):
            return _err("Lyn dev tools do not answer requests from other sites. Open the URL directly.", 403)
        refused = self._cross_origin_error(req)
        if refused is not None:
            return refused
        if self.guard is not None:
            # Only True lets a request in: a guard returning a user must not open Studio, which runs SQL
            return None if self.guard(req) is True else _err("Forbidden", 403)
        if not is_local_visitor(req):
            forwarded = remote_header(req.headers, through_server=req.through_server)
            why = f" (this request came through a proxy or tunnel, {forwarded})" if forwarded and is_loopback(req.remote_ip) else ""
            return _err(f"Lyn Studio is restricted to localhost unless an explicit guard is configured{why}", 403)
        return None

    def refuse_request(self, req: Request) -> Response | None:
        """The answer to a refused request: 404 Not Found, as if there were no Studio (H-01), where the contract has a
        403 with the reason. A page on another site, or a stranger, learns nothing, not even that Studio runs here;
        the reason goes to the server's log instead. Studio's own page never gets this answer."""
        refused = self.refusal(req)
        if refused is None:
            return None
        log.warning("Lyn Studio refused %s %s: %s", req.method, req.path, json.loads(refused.body_string)["error"])
        return Response.text("Not Found", status=404, headers={"cache-control": "no-store"})

    def allows(self, req: Request) -> bool:
        return self.refuse_request(req) is None

    def _studio_call_error(self, req: Request) -> Response | None:
        if req.header(HEADER) != "1":
            return _err("Missing X-Lyn-Studio header", 403)
        site = req.header("sec-fetch-site").strip().lower()
        if site and site not in ("same-origin", "none"):
            return _err("Cross-site requests to Lyn Studio are not allowed", 403)
        return self._cross_origin_error(req)

    def _mutation_error(self, req: Request) -> Response | None:
        if req.method != "POST":
            return _err("Method Not Allowed", 405, {"allow": "POST"})
        refused = self._studio_call_error(req)
        if refused is not None:
            return refused
        if req.body.strip() and not req.is_json:
            return _err("Studio requires application/json", 415)
        return None

    def _frame_error(self, req: Request) -> Response | None:
        if req.header("sec-fetch-site").strip().lower() != "same-origin":
            return Response.text(
                "Lyn Studio only shows this page inside Studio itself (it needs a browser that sends "
                "Sec-Fetch-Site: same-origin).",
                status=403,
                headers={"cache-control": "no-store"},
            )
        return self._cross_origin_error(req)

    # -- dispatch --

    def handle(self, req: Request) -> Response:
        refused = self.refuse_request(req)
        if refused is not None:
            return refused
        ActivityStore(self._project.config.cache_path).renew()  # Studio is in use: mails and runs are kept for it
        base = self._project.config.studio_path.rstrip("/")
        sub = req.path[len(base) :] if req.path.startswith(base) else req.path
        if sub in ("", "/"):
            if req.method not in ("GET", "HEAD"):
                return _err("Method Not Allowed", 405, {"allow": "GET, HEAD"})
            return Response.html(
                "" if req.method == "HEAD" else self.render_html(),
                headers={
                    "cache-control": "no-store",
                    "x-content-type-options": "nosniff",
                    "x-frame-options": "DENY",
                    "content-security-policy": "frame-ancestors 'none'",
                    "referrer-policy": "no-referrer",
                },
            )
        if sub.startswith("/api/"):
            return self._api(sub[len("/api/") :], req)
        return Response.text("Not Found", status=404)

    READ = "read"
    CALL = "call"
    MUTATION = "mutation"
    FRAME = "frame"

    def _actions(self) -> dict[str, tuple[str, Callable[[Request], Any]]]:
        from .studio_api import StudioApi

        api = StudioApi(self._project, self._profiler)
        R, C, M, F = self.READ, self.CALL, self.MUTATION, self.FRAME
        return {
            "overview": (R, api.overview),
            "routes": (R, api.routes),
            "graph": (R, api.graph),
            "services": (R, api.services),
            "middlewares": (R, api.middlewares),
            "impersonation": (R, api.impersonation),
            "impersonation/start": (M, api.impersonation_start),
            "impersonation/stop": (M, api.impersonation_stop),
            "env/reveal": (M, api.env_reveal),
            "db/tables": (R, api.db_tables),
            "db/rows": (R, api.db_rows),
            "db/query": (M, api.db_query),
            "migrations": (R, api.migrations),
            "migrations/run": (M, api.migrations_run),
            "migrations/rollback": (M, api.migrations_rollback),
            "queue": (R, api.queue),
            "queue/work": (M, api.queue_work),
            "queue/retry": (M, api.queue_retry),
            "queue/forget": (M, api.queue_forget),
            "db/connections": (R, api.db_connections),
            "live": (C, api.live),
            "live/send": (M, api.live_send),
            "schedules": (R, api.schedules),
            "schedules/run": (M, api.schedules_run),
            "mail": (C, api.mail),
            "mail/message": (C, api.mail_message),
            "mail/clear": (M, api.mail_clear),
            "cache": (R, api.cache),
            "cache/forget": (M, api.cache_forget),
            "cache/flush": (M, api.cache_flush),
            "profiler": (R, api.profiler),
            "profiler/clear": (M, api.profiler_clear),
            "ui/catalog": (R, api.ui_catalog),
            # These fetch code from GitHub (and the demo runs it): never for a request another page can send
            "ui/remote": (C, api.ui_remote),
            "ui/remote/preview": (C, api.ui_remote_preview),
            "ui/remote/demo": (F, api.ui_remote_demo),
            "ui/remote/install": (M, api.ui_remote_install),
            "ui/add": (M, api.ui_add),
            "ui/crud": (M, api.ui_crud),
            "ui/export": (M, api.ui_export),
            "ui/install": (M, api.ui_install),
            "diagnostics": (R, api.diagnostics),
        }

    def _api(self, action: str, req: Request) -> Response:
        found = self._actions().get(action)
        if found is None:
            if req.header(HEADER) != "1":
                return _err("Missing X-Lyn-Studio header", 403)
            return _err("Unknown studio endpoint", 404)
        kind, fn = found
        if kind == self.FRAME:
            refused = self._frame_error(req)
        elif kind == self.MUTATION:
            refused = self._mutation_error(req)
        else:
            # lyn-python asks every API call for the header, reads too: a GET from another site can't add it
            refused = self._studio_call_error(req)
        if refused is not None:
            return refused
        try:
            if kind == self.MUTATION and req.body.strip() and not isinstance(req.json, dict):
                raise StudioError("Send a JSON object", 400)
            out = fn(req)
        except StudioError as exc:
            return _err(message(exc), exc.status)
        except Exception as exc:
            from .errors import RpcError

            if isinstance(exc, RpcError):
                return _err(message(exc), exc.status)
            return _err(message(exc) or type(exc).__name__, 500)
        if isinstance(out, Response):
            out.headers.setdefault("cache-control", "no-store")
            return out
        return Response.json(out, headers={"cache-control": "no-store"})

    @staticmethod
    def render_html() -> str:
        """lyn/devui/studio.html with the shared graph view put in for its one placeholder (docs/studio-api.md)."""
        from .port_info import fill

        return fill(read_ui_file("studio.html"), {"__STUDIO_GRAPH_JS__": read_ui_file("studio-graph.js")})
