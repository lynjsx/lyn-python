"""The actions of Lyn Studio's API (`/_lyn/studio/api/<action>`): the contract in docs/studio-api.md of lyn-php,
with lyn-python's names. lyn/studio.py checks every request (Host, other sites, who, and per action the header,
POST and same origin) before it gets here; these methods only do the work and give the JSON the page reads.
"""

from __future__ import annotations

import ast
import json
import logging
import os
import re
import time
from typing import Any

from . import _masking, table_reader, task_runs
from ._masking import is_secret_setting, message
from ._sources import target as source_target
from .activity_store import ActivityStore
from .auth import Auth
from .cache import Cache
from .db import Db
from .env import MASK, Env
from .errors import CompileError
from .http.request import Request, json_depth_ok, parse_json
from .http.response import Response, without_controls
from .migrations import Migrator
from .port_info import STUDIO_FEATURES, framework, studio_text
from .queue import Queue
from .runtime.live_hub import LiveHub
from .runtime.live_transports import DatabaseTransport, RedisTransport
from .studio import ENV_PREFIXES, RequestProfiler, StudioError, json_safe, shown_row, with_id

log = logging.getLogger("lyn.studio")

MAX_SQL_ROWS = 200
LIVE_EVENTS = 50
LIVE_CHANNELS = 200
LIVE_CHANNELS_AMONG = 1000  # the newest events whose channels are listed
LIVE_PAYLOAD_SHOWN = 8 * 1024
LIVE_PAYLOAD_SENT = 64 * 1024
# Decorators that aren't rules for who may call: the route is shown in its own column
_NOT_RULES = ("route", "admin")
_HEX_COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


def _decorators(node: Any) -> list[str]:
    """A function's guard decorators as written (`@auth("admin")`, `@rate_limit(max=5, per=60)`)."""
    out: list[str] = []
    for dec in getattr(node, "decorator_list", None) or []:
        head = dec.func if isinstance(dec, ast.Call) else dec
        name = head.id if isinstance(head, ast.Name) else head.attr if isinstance(head, ast.Attribute) else ""
        if name in _NOT_RULES:
            continue
        out.append("@" + ast.unparse(dec))
    return out


def _is_optional(param: Any) -> bool:
    return param.default_code is not None or param.kind not in ("req", "keyreq")


class _Fields:
    """The JSON object a call sends, read by field: one of the wrong type is a 422 that names it, never what Python
    makes of it (str() of a list is a name nobody typed)."""

    def __init__(self, req: Request) -> None:
        # (Studio._api refuses a body that is something other than an object)
        self.fields: dict[str, Any] = req.json if req.body.strip() else {}

    def text(self, key: str) -> str:
        """Text (or a number, as text); "" when it is missing or null."""
        value = self.fields.get(key)
        if value is None:
            return ""
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            raise StudioError(f'"{key}" must be text', 422)
        return str(value)

    def id(self, key: str = "id") -> int | str | None:
        """An id as it was sent, a number or text: "7" and 7 can be different ids. None when it is missing or empty."""
        value = self.fields.get(key)
        if value is None or (isinstance(value, str) and not value.strip()):
            return None
        if isinstance(value, bool) or not isinstance(value, (str, int)):
            raise StudioError(f'"{key}" must be an id: a whole number or text', 422)
        return value

    def number(self, key: str, default: int, least: int, most: int) -> int:
        value = self.fields.get(key)
        if value is None:
            return default
        if isinstance(value, bool) or not isinstance(value, (str, int)) or not re.fullmatch(r"-?[0-9]{1,18}", str(value)):
            raise StudioError(f'"{key}" must be a whole number', 422)
        return max(least, min(most, int(value)))

    def flag(self, key: str) -> bool:
        """What switches something on does so for true and 1 only."""
        value = self.fields.get(key)
        if value is None or isinstance(value, bool):
            return value is True
        if not isinstance(value, (str, int)) or str(value) not in ("", "0", "1"):
            raise StudioError(f'"{key}" must be true or false', 422)
        return str(value) == "1"


class StudioApi:
    def __init__(self, project: Any, profiler: RequestProfiler) -> None:
        self._project = project
        self._profiler = profiler

    # --- helpers ------------------------------------------------------------------------------------------------

    @property
    def _cfg(self) -> Any:
        return self._project.config

    def _rel(self, path: str) -> str:
        root = os.path.realpath(self._cfg.root)
        real = os.path.realpath(path)
        return os.path.relpath(real, root).replace(os.sep, "/") if real.startswith(root + os.sep) else path

    def _boot(self) -> None:
        self._project.boot()

    def _connection_name(self, asked: str) -> str:
        """The connection an action is for: the default one when none is named, else one of the app's, spelled the
        same."""
        self._boot()
        if asked and asked not in Db.connection_names():
            raise StudioError(f'No connection is called "{_masking.cut(asked, 100)}"', 404)
        return asked or "default"

    @staticmethod
    def _need_db(name: str = "default") -> None:
        if not Db.has_connection(name):
            raise StudioError("Database is not connected", 400)

    def _components_dir(self) -> str:
        from .ui.kit import UiKit

        return UiKit.components_dir(self._cfg.root)

    # --- overview -----------------------------------------------------------------------------------------------

    def _env_rows(self) -> list[dict[str, Any]]:
        """The LYN_ / PYTHON / ... process variables and every value loaded from a .env file by Env.load. A secret
        arrives with its middle hidden and `masked` set; its full value only through env/reveal, and only for a
        value from a .env file."""
        rows: dict[str, str] = {}
        for k in sorted(os.environ.keys()):
            if k.startswith(ENV_PREFIXES) or k in ("APP_ENV", "APP_NAME"):
                rows[k] = os.environ.get(k, "")
        for k in Env.loaded_keys():
            rows[k] = Env.loaded(k) or ""
        out: list[dict[str, Any]] = []
        for k in sorted(rows):
            val = rows[k]
            secret = is_secret_setting(k)
            shown = (Env.mask_middle(val) if val else MASK + " (redacted)") if secret else val
            out.append({"key": k, "value": shown, "masked": secret, "fromFile": Env.loaded(k) is not None})
        return out

    def overview(self, req: Request) -> dict[str, Any]:
        t0 = time.perf_counter()
        try:
            changed = self._project.refresh()
        except Exception:
            changed = False  # a file that doesn't compile: Diagnostics shows it
        refresh_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        total = len(self._project.compiled_files)
        if changed or self._profiler.last_compile() is None:
            self._profiler.record_compile(refresh_ms, total if changed else 0, total)
        comps = list(self._project.components.values())
        interactive = sum(1 for c in comps if c["def"].is_interactive)
        entries = self._profiler.entries()
        errors = sum(1 for e in entries if int(e.get("status") or 200) >= 500 or e.get("error"))
        self._boot()
        # (never an error of the database's: this is the first thing Studio asks for)
        connected, tables = Db.has_connection(), 0
        driver = Db.drivers().get("default")
        if connected:
            try:
                conn = Db.connection()
                driver, tables = conn.dialect, len(conn.tables())
            except Exception as exc:
                log.warning("the database can't be reached: %s", message(exc))
                connected = False
        return {
            "pythonVersion": framework()["runtimeVersion"],
            "root": self._cfg.root,
            "navigation": self._cfg.navigation,
            "filesCount": total,
            "componentsCount": len(comps),
            "interactiveComponentsCount": interactive,
            "staticComponentsCount": len(comps) - interactive,
            "pagesCount": len(self._project.page_routes),
            "endpointsCount": len(self._project.endpoint_routes),
            "serverFunctionsCount": len(self._project.server_registry.names()),
            "dbConnected": connected,
            "dbDriver": driver,
            "tablesCount": tables,
            "recentRequests": len(entries),
            "recentErrors": errors,
            "lastCompile": self._profiler.last_compile(),
            "refreshMs": refresh_ms,
            "env": self._env_rows(),
            "framework": framework(self._cfg.extension),
            "features": list(STUDIO_FEATURES),
            "text": studio_text(),
        }

    def env_reveal(self, req: Request) -> Any:
        key = _Fields(req).text("key")
        value = Env.loaded(key) if key else None
        if value is None:
            raise StudioError("Unknown .env variable", 404)
        return {"key": key, "value": value}

    # --- routes -------------------------------------------------------------------------------------------------

    def _server_functions(self) -> list[tuple[str, Any, Any]]:
        """(file, compiled file, function) for every server function, in file order."""
        registry = self._project.server_registry
        out = []
        for file, cf in self._project.compiled_files.items():
            for fn in cf.functions:
                if fn.called_from_handlers and registry.is_registered(fn.name):
                    out.append((file, cf, fn))
        return out

    @staticmethod
    def _callers(cf: Any, name: str) -> list[str]:
        found = []
        for comp in cf.components:
            if any(isinstance(n, ast.Name) and n.id == name for n in ast.walk(comp.ast_node)):
                found.append(comp.name)
        return found

    def routes(self, req: Request) -> dict[str, Any]:
        self._project.refresh()
        self._boot()
        pages = [
            {
                "method": "GET",
                "path": without_controls(r.pattern),
                "component": r.comp_def.name,
                "layouts": [name for _, name in r.layouts],
                "attributes": _decorators(r.comp_def.ast_node),
                "file": self._rel(r.file),
                "line": r.comp_def.line,
            }
            for r in self._project.page_routes
        ]
        endpoints = [
            {
                "method": method,
                "path": r.pattern,
                "function": r.fn_def.name,
                "params": [{"name": p.name, "type": p.annotation, "optional": _is_optional(p)} for p in r.fn_def.params],
                "attributes": _decorators(r.fn_def.ast_node),
                "file": self._rel(r.file),
                "line": r.fn_def.line,
            }
            for r in self._project.endpoint_routes
            for method in r.methods
        ]
        functions = []
        for file, cf, fn in self._server_functions():
            params = [
                {"name": p.name, "type": p.annotation or "Any", "optional": _is_optional(p)}
                for p in fn.params
            ]
            sig = ", ".join(f"{p.name}: {p.annotation}" if p.annotation else p.name for p in fn.params)
            functions.append(
                {
                    "function": fn.name,
                    "path": self._rel(file),
                    "line": fn.line,
                    "callers": self._callers(cf, fn.name),
                    "params": params,
                    "signature": f"{fn.name}({sig})",
                    "attributes": _decorators(fn.ast_node),
                }
            )
        return {"pages": pages, "endpoints": endpoints, "serverFunctions": functions}

    def graph(self, req: Request) -> Any:
        return self._project.graph()

    def services(self, req: Request) -> dict[str, Any]:
        from .service import Service

        self._boot()
        by_service = self._project.server_registry.service_functions()
        out = []
        for name, entry in sorted(Service.registry().items()):
            urls = list(entry.get("urls") or [entry.get("url")])
            out.append(
                {
                    "name": name,
                    "url": entry.get("url"),
                    "urls": urls,
                    "replicas": len(urls),
                    # lyn-python routes by function (@service("name")), not by name prefix: the functions it runs
                    "prefixes": by_service.get(name, []),
                    "timeoutSeconds": entry.get("timeout"),
                    "retries": max(0, len(urls) - 1),
                    "signed": bool(entry.get("secret")),
                }
            )
        return {"self": os.environ.get("LYN_SPLIT_ROLE") or "app", "services": out}

    # --- auth & middleware --------------------------------------------------------------------------------------

    @staticmethod
    def _callable_name(fn: Any) -> str:
        name = getattr(fn, "__qualname__", None) or getattr(fn, "__name__", None) or type(fn).__name__
        mod = getattr(fn, "__module__", None)
        return f"{mod}.{name}" if mod and mod not in ("builtins", "lyn_project_bootstrap") else str(name)

    def middlewares(self, req: Request) -> dict[str, Any]:
        self._project.refresh()
        self._boot()
        app = self._project.app
        global_stack = [f'lyn.json "middleware": {n}' for n in self._cfg.middleware]
        global_stack += [self._callable_name(mw) for mw in (getattr(app, "_middlewares", None) or [])]
        matrix: list[dict[str, Any]] = []

        def row(kind: str, method: str, target: str, symbol: str, node: Any) -> None:
            attrs = _decorators(node)
            protected = any(a.startswith(("@auth", "@permission")) for a in attrs)
            matrix.append({"kind": kind, "method": method, "target": target, "symbol": symbol, "middlewares": attrs, "protected": protected})

        for r in self._project.page_routes:
            row("page", "GET", r.pattern, r.comp_def.name, r.comp_def.ast_node)
        for r in self._project.endpoint_routes:
            row("endpoint", ",".join(r.methods), r.pattern, r.fn_def.name, r.fn_def.ast_node)
        for _file, _cf, fn in self._server_functions():
            row("rpc", "RPC", f"{fn.name}()", fn.name, fn.ast_node)
        builtin = [
            {"name": "Auth.security_headers_middleware()", "usage": "app.use(Auth.security_headers_middleware())",
             "description": "Adds X-Content-Type-Options, X-Frame-Options and Referrer-Policy (every response gets them anyway: lyn.json's \"security_headers\")"},
            {"name": "Auth.cors_middleware()", "usage": 'app.use(Auth.cors_middleware(origin="https://app.example"))',
             "description": "Configurable CORS headers & OPTIONS preflight (never on Studio or the Admin Console)"},
            {"name": "@auth", "usage": '@auth or @auth("admin")',
             "description": "Requires a signed-in user and, with an ability, Auth.can() (302 to the login page on pages, 401/403 on API/RPC)"},
            {"name": "@rate_limit", "usage": "@rate_limit(max=60, per=60)", "description": "Per-address rate limiter with HTTP 429 & Retry-After"},
            {"name": "@permission", "usage": '@permission("tasks.export")', "description": "Requires an RBAC permission (Admin Console > Access Control)"},
            {"name": "@middleware", "usage": '@middleware("verified")',
             "description": "Runs middleware defined with Middleware.define(...) around a page, endpoint or server function"},
        ]  # fmt: skip
        return {"global": global_stack, "builtin": builtin, "routes": matrix}

    def _impersonation_state(self) -> dict[str, Any]:
        Auth.clear_cache()
        user = Auth.user()
        shown = Auth.public_user(user)
        return {
            "currentUser": shown_row(with_id(shown)) if isinstance(shown, dict) else json_safe(shown),
            "isImpersonating": Auth.is_impersonating(),
            "impersonatorId": json_safe(Auth.impersonator_id()),
        }

    def impersonation(self, req: Request) -> dict[str, Any]:
        self._boot()
        accounts = Auth.impersonatable_accounts(50)
        return {**self._impersonation_state(), "accounts": [shown_row(with_id(a)) for a in accounts]}

    def impersonation_start(self, req: Request) -> dict[str, Any]:
        self._boot()
        data = _Fields(req)
        want_id, email = data.id(), data.text("email").strip()
        if want_id is None and not email:
            raise StudioError("Specify an account id or email to impersonate", 400)
        # Only an account that exists: signing in as a made-up id would throw away who is signed in now
        target = Auth.account(want_id) if want_id is not None else Auth.account_by_email(email)
        if target is None:
            raise StudioError("No such account", 404)
        if self._cfg.auth_resolver is not None or not Auth.can_impersonate():
            raise StudioError(
                "The app decides itself who is signed in (auth_resolver or current_user_resolver), so Studio can't switch the account", 409
            )
        Auth.impersonate(target)
        return {"ok": True, **self._impersonation_state()}

    def impersonation_stop(self, req: Request) -> dict[str, Any]:
        self._boot()
        Auth.stop_impersonating()
        return {"ok": True, **self._impersonation_state()}

    # --- database -----------------------------------------------------------------------------------------------

    def db_connections(self, req: Request) -> dict[str, Any]:
        """The connections the app registered, by name. Opens none."""
        self._boot()
        drivers = Db.drivers()
        names = sorted(drivers, key=lambda name: name != "default")  # (the others stay in their order)
        return {
            "default": "default" if "default" in drivers else None,
            "connections": [{"name": name, "driver": drivers[name]} for name in names],
        }

    def db_tables(self, req: Request) -> dict[str, Any]:
        connection = self._connection_name(req.query.get("connection", ""))
        if not Db.has_connection(connection):
            return {"connected": False, "tables": []}
        conn = Db.connection(connection)  # one that can't be reached: the page shows the error
        names = conn.tables()
        tables: list[dict[str, Any]] = []
        for name in names:
            try:
                # Only the app's main database is counted: another one may be a warehouse with billions of rows
                rows = table_reader.count(conn, name) if connection == "default" else None
                tables.append({"name": name, "rows": rows, "columns": table_reader.columns(conn, name)})
            except Exception as exc:
                # One that can't be read (a virtual table without its module) doesn't take the others with it
                tables.append({"name": name, "rows": None, "columns": [], "error": message(exc)})
        return {"connected": True, "driver": conn.dialect, "tables": tables}

    def db_rows(self, req: Request) -> dict[str, Any]:
        connection = self._connection_name(req.query.get("connection", ""))
        self._need_db(connection)
        conn = Db.connection(connection)
        table = str(req.query.get("table", ""))
        if not table or table not in conn.tables():
            raise StudioError("Unknown table", 404)

        def number(name: str, default: int) -> int:
            raw = str(req.query.get(name, ""))
            return int(raw) if raw.isascii() and raw.isdigit() and len(raw) < 10 else default

        per_page = max(1, min(100, number("perPage", 25)))
        total = table_reader.count(conn, table)
        last = max(1, -(-total // per_page))
        page = min(last, max(1, number("page", 1)))
        columns = table_reader.columns(conn, table)
        rows = table_reader.rows(conn, table, columns, per_page, (page - 1) * per_page)
        return {
            "items": [shown_row(row) for row in rows],
            "total": total,
            "page": page,
            "perPage": per_page,
            "lastPage": last,
            "hasMore": page < last,
            "columns": columns,
        }

    def db_query(self, req: Request) -> dict[str, Any]:
        from . import sql_guard

        data = _Fields(req)
        connection = self._connection_name(data.text("connection"))
        self._need_db(connection)
        sql, allow_write = data.text("sql").strip(), data.flag("allowWrite")
        if not sql:
            raise StudioError("SQL query is required", 400)
        conn = Db.connection(connection)
        problem = sql_guard.problem(sql, conn.dialect)
        if problem is not None and not allow_write:
            raise StudioError(f'Not run, because {problem}. To run it anyway, enable "Allow write queries"', 403)
        start = time.perf_counter()
        if problem is None:
            with sql_guard.time_limit(conn):
                rows, count = sql_guard.select(conn, sql, MAX_SQL_ROWS)
            ms = round((time.perf_counter() - start) * 1000.0, 2)
            return {"type": "select", "rows": [json_safe(r) for r in rows], "count": count, "durationMs": ms}
        if (why := sql_guard.connection_problem(sql, conn.dialect)) is not None:
            raise StudioError(f"Not run, because {why}: what the app writes next would go wrong", 422)
        with sql_guard.time_limit(conn):
            affected = conn.execute_rowcount(sql)
        ms = round((time.perf_counter() - start) * 1000.0, 2)
        return {"type": "statement", "affected": affected, "durationMs": ms}

    # --- migrations ---------------------------------------------------------------------------------------------

    def _migration_rows(self, connection: str) -> list[dict[str, Any]]:
        return [
            {"migration": r["name"], "status": "ran" if r.get("applied_at") else "pending", "batch": r.get("batch"), "ran_at": r.get("applied_at")}
            for r in Migrator(Db.connection(connection)).status(self._cfg.migrations_path)
        ]

    def migrations(self, req: Request) -> dict[str, Any]:
        connection = self._connection_name(req.query.get("connection", ""))
        if not Db.has_connection(connection):
            return {"connected": False, "migrations": []}
        rows = self._migration_rows(connection)
        return {"connected": True, "directory": self._cfg.migrations_path, "runnable": True, "migrations": rows}

    def migrations_run(self, req: Request) -> dict[str, Any]:
        connection = self._connection_name(_Fields(req).text("connection"))
        self._need_db(connection)
        with Db.as_default(connection):  # what a migration doesn't name a connection for must not reach the app's main one
            applied = Migrator(Db.connection(connection)).run_dir(self._cfg.migrations_path)
        return {"ok": True, "applied": applied, "migrations": self._migration_rows(connection)}

    def migrations_rollback(self, req: Request) -> dict[str, Any]:
        connection = self._connection_name(_Fields(req).text("connection"))
        self._need_db(connection)
        with Db.as_default(connection):
            undone = Migrator(Db.connection(connection)).rollback(self._cfg.migrations_path, steps=1)
        return {"ok": True, "rolledBack": undone, "migrations": self._migration_rows(connection)}

    # --- queue --------------------------------------------------------------------------------------------------

    @staticmethod
    def _queue_stats() -> dict[str, Any]:
        counts = Queue.manager().counts()
        # lyn-python has one queue
        return {**counts, "queues": {"default": counts["pending"] + counts["delayed"] + counts["reserved"]}}

    @staticmethod
    def _masked(text: Any) -> str | None:
        return None if text is None else _masking.secrets(str(text))

    @staticmethod
    def _ts(value: Any) -> int | None:
        return int(value) if isinstance(value, (int, float)) else None

    def queue(self, req: Request) -> dict[str, Any]:
        self._boot()
        manager = Queue.manager()
        connected, made = manager.store_is_there()
        if not connected:
            return {"connected": False, "initialized": False, "stats": None, "jobs": [], "failed": [], "progress": []}
        active, failed, recent = manager.newest(50, 50, 25) if made else ([], [], [])
        nothing = {"pending": 0, "delayed": 0, "reserved": 0, "failed": 0, "queues": {"default": 0}}
        jobs = [
            {
                "id": r["id"],
                "jobId": r["id"],
                "queue": "default",
                "name": r["name"],
                "payload": json_safe(r.get("payload")),
                "attempts": r.get("attempts", 0),
                "maxAttempts": r.get("max_attempts"),
                "priority": r.get("priority", 0),
                "availableAt": self._ts(r.get("available_at")),
                "reservedAt": self._ts(r.get("lease_until")) if r["status"] == "running" else None,
                "reservedBy": None,
                "uniqueKey": r.get("unique_key"),
                "lastError": self._masked(r.get("error")),
                "createdAt": self._ts(r.get("created_at")),
            }
            for r in active
        ]
        dead = [
            {
                "id": r["id"],
                "jobId": r["id"],
                "queue": "default",
                "name": r["name"],
                "payload": json.dumps(json_safe(r.get("payload")), ensure_ascii=False),
                "exception_class": r.get("error_class") or "",
                "error_message": self._masked(r.get("error")) or "",
                "trace": None,  # it goes to the log
                "attempts": r.get("attempts", 0),
                "failed_at": self._ts(manager.updated_at(r)),
            }
            for r in failed
        ]
        progress = [
            {
                "jobId": r["id"],
                "queue": "default",
                "name": r["name"],
                "status": r["status"],
                "progress": r.get("percent", 0),
                "message": self._masked(r.get("message")) or "",  # (of a failed job: its error)
                "result": json_safe(r.get("result")),
                "error": self._masked(r.get("error")),
                "updatedAt": self._ts(manager.updated_at(r)),
            }
            for r in recent
        ]
        return {"connected": True, "initialized": made, "stats": self._queue_stats() if made else nothing, "jobs": jobs, "failed": dead, "progress": progress}

    def _queue_fields(self, req: Request) -> _Fields:
        """The fields of an action on the queue, whose jobs need a store."""
        self._boot()
        if not Queue.manager().store_is_there()[0]:
            raise StudioError("Database is not connected", 400)
        return _Fields(req)

    @staticmethod
    def _failed_job(data: _Fields) -> str:
        want = data.id()
        if want is None:
            raise StudioError("Specify a failed job id or all=true", 400)
        if not Queue.manager().is_failed(str(want)):
            raise StudioError("No failed job has this id", 404)
        return str(want)

    def queue_work(self, req: Request) -> dict[str, Any]:
        data = self._queue_fields(req)
        asked, max_jobs = data.text("queue"), data.number("maxJobs", 25, 1, 100)
        processed = 0
        # (there is one queue: another one's jobs aren't these)
        while asked in ("", "default") and processed < max_jobs and Queue.work_next() is not None:
            processed += 1
        return {"ok": True, "processed": processed, "stats": self._queue_stats()}

    def queue_retry(self, req: Request) -> dict[str, Any]:
        data = self._queue_fields(req)
        if data.flag("all"):
            return {"ok": True, "retried": Queue.retry_failed(), "stats": self._queue_stats()}
        job = self._failed_job(data)
        return {"ok": True, "retried": Queue.retry_failed(job), "jobId": job, "stats": self._queue_stats()}

    def queue_forget(self, req: Request) -> dict[str, Any]:
        data = self._queue_fields(req)
        if data.flag("all"):
            return {"ok": True, "removed": Queue.forget_failed(), "stats": self._queue_stats()}
        removed = Queue.forget_failed(self._failed_job(data))
        return {"ok": removed > 0, "removed": removed, "stats": self._queue_stats()}

    # --- cache --------------------------------------------------------------------------------------------------

    def cache(self, req: Request) -> dict[str, Any]:
        """The cache's keys, never the values: those may be what one visitor saw."""
        self._boot()
        store = Cache.store()
        listing = getattr(store, "entries", None)
        out: dict[str, Any] = {"store": type(store).__name__, "listed": callable(listing), "entries": [], "now": int(time.time()), "error": None}
        if callable(listing):
            try:
                out["entries"] = listing(200)
            except Exception as exc:
                out["error"] = message(exc)
        return out

    def cache_forget(self, req: Request) -> dict[str, Any]:
        self._boot()
        key = _Fields(req).text("key")
        if not key:
            raise StudioError("Missing key", 422)
        return {"ok": bool(Cache.forget(key))}

    def cache_flush(self, req: Request) -> dict[str, Any]:
        self._boot()
        return {"ok": bool(Cache.flush())}

    # --- activity -----------------------------------------------------------------------------------------------

    @staticmethod
    def _transport() -> str:
        """What the live events go through (never where it is). Opens nothing."""
        transport = LiveHub._transport
        if transport is None:
            return "memory"
        return {DatabaseTransport: "database", RedisTransport: "redis"}.get(type(transport), type(transport).__name__)

    def live(self, req: Request) -> dict[str, Any]:
        self._boot()
        name, shared, events, error = self._transport(), False, None, None
        among: list[str] = []
        try:
            asks = getattr(LiveHub._transport, "shared", None)  # whether the app's other processes see them
            shared = bool(asks()) if callable(asks) else False
            if LiveHub._transport is not None and not hasattr(LiveHub._transport, "listing"):
                error = f"{name} has no listing(), so its events can't be shown"
            else:
                newest, among = LiveHub.listing(LIVE_EVENTS, LIVE_CHANNELS_AMONG)
                events = [
                    {
                        "id": e["id"],
                        "channel": _masking.valid(e["channel"]),
                        "event": None,  # events have no names here
                        "payload": _masking.start(e["payload"], LIVE_PAYLOAD_SHOWN)[0],
                        "createdAt": e["ts"],
                    }
                    for e in newest
                ]
        except Exception as exc:
            error = message(exc) or type(exc).__name__
        # Streams wait in one queue for all channels, so nobody knows how many follow one
        channels = [{"name": c, "pattern": "*" in c, "subscribers": None} for c in dict.fromkeys([*LiveHub.channel_patterns(), *among])]
        return {
            "transport": name,
            "scope": "shared" if shared else "process",
            "history": "all",
            "payloads": True,
            "error": error,
            "channels": channels[:LIVE_CHANNELS],
            "events": events,
        }

    def live_send(self, req: Request) -> dict[str, Any]:
        self._boot()
        data = _Fields(req)
        channel, text = data.text("channel").strip(), data.text("payload")
        if not channel:
            raise StudioError("A channel is required", 400)
        if "*" in channel:
            raise StudioError(f'"{_masking.cut(channel, 100)}" stands for many channels: write the name of one', 422)
        if len(text) > LIVE_PAYLOAD_SENT or len(text.encode("utf-8", "replace")) > LIVE_PAYLOAD_SENT:
            raise StudioError('"payload" is longer than 64 KiB', 422)
        try:
            payload = parse_json(text) if text.strip(" \t\r\n") else None
            if not json_depth_ok(payload):
                raise ValueError
        except (ValueError, RecursionError):
            raise StudioError('"payload" isn\'t valid JSON', 422) from None
        try:
            LiveHub.notify(channel, payload)
        except Exception:
            log.exception("an event that Studio was to send wasn't published")
            raise StudioError("The event wasn't published: the server's log says why", 500) from None
        return {"ok": True, "registered": LiveHub.has_channel(channel)}

    @property
    def _activity(self) -> ActivityStore:
        return ActivityStore(self._cfg.cache_path)

    def schedules(self, req: Request) -> dict[str, Any]:
        self._boot()
        return {"scope": "shared", "tasks": task_runs.listing(self._activity)}

    def schedules_run(self, req: Request) -> dict[str, Any]:
        self._boot()
        wanted = _Fields(req).id()
        if wanted is None:
            raise StudioError("An id is required", 400)
        if task_runs.find(str(wanted)) is None:
            raise StudioError("No task has this id", 404)
        # A worker of a WSGI or ASGI server may be the only one, and its server may end one that takes long
        return task_runs.run_now(self._cfg.root, str(wanted), task_runs.WAIT_IN_WORKER if req.through_server else task_runs.WAIT)

    _MAIL_LIST = ("sentAt", "to", "recipients", "subject", "transport", "status", "error")

    def mail(self, req: Request) -> dict[str, Any]:
        mails = self._activity.mails()
        return {"scope": "shared", "messages": [{"id": i, **{k: m[k] for k in self._MAIL_LIST}} for i, m in mails.items()]}

    def mail_message(self, req: Request) -> dict[str, Any]:
        wanted = str(req.query.get("id", "")).strip()
        if not wanted:
            raise StudioError("An id is required", 400)
        found = self._activity.mails().get(wanted)
        if found is None:
            raise StudioError("This mail is no longer kept", 404)
        return {"id": wanted, **found}

    def mail_clear(self, req: Request) -> dict[str, Any]:
        self._activity.clear_mails()
        return {"ok": True}

    # --- profiler & diagnostics ---------------------------------------------------------------------------------

    def profiler(self, req: Request) -> dict[str, Any]:
        return {"entries": self._profiler.entries()}

    def profiler_clear(self, req: Request) -> dict[str, Any]:
        self._profiler.clear()
        return {"ok": True}

    def _found(self) -> list[CompileError]:
        errors = self._project.check()
        try:
            self._project.refresh()
        except CompileError as exc:  # also one whose code fails while the file loads, which check() doesn't do
            if str(exc) not in {str(e) for e in errors}:
                errors.append(exc)
        return errors

    def diagnostics(self, req: Request) -> dict[str, Any]:
        problems = [
            {"message": message(e.raw_message), "file": self._rel(e.file), "line": e.line, "column": e.col} for e in self._found()
        ]
        files = [self._rel(f) for f in self._project._discover_files()]
        errors = dict.fromkeys(files, 0)
        for p in problems:
            errors[p["file"]] = errors.get(p["file"], 0) + 1  # (one that isn't checked by itself too: the bootstrap file)
        checked = [{"file": f, "errors": n, "warnings": 0} for f, n in sorted(errors.items(), key=lambda e: (-e[1], e[0]))]
        return {"files": len(files), "checked": checked, "problems": problems}

    # --- UI & generator -----------------------------------------------------------------------------------------

    def _project_files(self) -> list[str]:
        root = os.path.realpath(self._cfg.root)
        files = []
        for f in self._project.compiled_files.keys():
            real = os.path.realpath(f)
            if real.startswith(root + os.sep):
                files.append(os.path.relpath(real, root).replace(os.sep, "/"))
        return sorted(files)

    def _installed(self, name: str) -> bool:
        from .ui.kit import UiError, UiKit

        try:
            return os.path.isfile(source_target(self._components_dir(), UiKit.sanitize_name(name)))
        except UiError:
            return False

    def _components_rel(self) -> str | None:
        from .ui.kit import UiError

        try:
            return self._rel(self._components_dir())
        except UiError:
            return None

    def ui_catalog(self, req: Request) -> dict[str, Any]:
        from .ui.kit import UiKit

        self._boot()
        catalog = [
            {
                "name": item["name"],
                "version": item.get("version"),
                "category": item.get("category"),
                "description": item.get("description"),
                "tags": item.get("tags") or [],
                "installed": self._installed(item["name"]),
            }
            for item in UiKit.catalog().values()
        ]
        tables: list[str] = []
        if Db.has_connection():
            try:
                tables = [t for t in Db.connection().tables() if not t.startswith("_lyn_")]
            except Exception:
                tables = []
        return {
            "catalog": catalog,
            "componentsDir": self._components_rel(),
            # Python has no namespaces: components are found by name in the project's source folders
            "componentsNamespace": "",
            "tables": tables,
            "files": self._project_files(),
        }

    @staticmethod
    def _repo_branch(values: Any) -> tuple[str, str]:
        from .ui.registry import DEFAULT_BRANCH, DEFAULT_REPO

        repo = str(values.get("repo") or "").strip() or DEFAULT_REPO
        branch = str(values.get("branch") or "").strip() or DEFAULT_BRANCH
        return repo, branch

    def _refresh(self) -> None:
        """Takes up what was written. A file that didn't compile before is Diagnostics' to show, not this action's."""
        try:
            self._project.refresh()
        except CompileError:
            pass

    def _ui_errors(self, fn: Any) -> Any:
        from .errors import LynError

        try:
            return fn()
        except (CompileError, LynError) as exc:
            raise StudioError(str(exc), 400) from exc

    def ui_remote(self, req: Request) -> dict[str, Any]:
        from .ui.registry import RemoteRegistry

        repo, branch = self._repo_branch(req.query)
        data = self._ui_errors(lambda: RemoteRegistry.list(repo, branch, self._cfg.cache_path, req.query.get("refresh") == "1"))
        for item in data.get("items", []):
            item["installed"] = self._installed(item["name"])
        data["componentsDir"] = self._components_rel()
        data["componentsNamespace"] = ""
        return data

    def ui_remote_preview(self, req: Request) -> dict[str, Any]:
        from .ui.registry import RemoteRegistry

        file = str(req.query.get("file", "")).strip()
        if not file:
            raise StudioError("File parameter is required", 400)
        repo, branch = self._repo_branch(req.query)
        return self._ui_errors(lambda: RemoteRegistry.preview(file, repo, branch))

    def ui_remote_demo(self, req: Request) -> Response:
        """The component and its demo, compiled, as a page for Studio's iframe. It is served with a CSP sandbox: the
        demo's scripts run, but in an opaque origin, so code from GitHub can't call Studio's API or the app."""
        from .ui.registry import RemoteRegistry
        from .ui.studio import render_remote_demo

        file = str(req.query.get("file", "")).strip()
        demo = str(req.query.get("demo", "")).strip()
        if not file or not demo:
            return self._demo_answer(Response.text("Both file and demo parameters are required", status=400))
        repo, branch = self._repo_branch(req.query)
        try:
            comp = RemoteRegistry.preview(file, repo, branch)
            shown = RemoteRegistry.preview(demo, repo, comp["commit"])
            return self._demo_answer(Response.html(render_remote_demo(RemoteRegistry._base_name(file), comp["source"], shown["source"])))
        except Exception as exc:
            return self._demo_answer(Response.text(message(f"The demo could not be shown: {exc}"), status=500))

    @staticmethod
    def _demo_answer(res: Response) -> Response:
        """An opaque origin, also when the address is opened by itself, and for what an error quotes."""
        res.headers.update(
            {
                "cache-control": "no-store",
                "content-security-policy": "sandbox allow-scripts; frame-ancestors 'self'; form-action 'none'; base-uri 'none'",
                "x-frame-options": "SAMEORIGIN",
                "x-content-type-options": "nosniff",
                "referrer-policy": "no-referrer",
            }
        )
        return res

    def ui_remote_install(self, req: Request) -> dict[str, Any]:
        from .ui.registry import RemoteRegistry

        data = _Fields(req)
        file = data.text("file").strip()
        if not file:
            raise StudioError("Component file is required", 400)
        repo, branch = self._repo_branch({"repo": data.text("repo"), "branch": data.text("branch")})
        # The commit the user looked at, not wherever the branch points by now
        commit = data.text("commit").strip().lower() or None
        if commit is not None and not _HEX_COMMIT.fullmatch(commit):
            raise StudioError('"commit" must be a full commit id (40 or 64 hexadecimal digits)', 422)
        force = data.flag("force")
        res = self._ui_errors(
            lambda: RemoteRegistry.install(
                file,
                self._components_dir(),
                repo,
                branch,
                overwrite=force,
                commit=commit,
                problem=self._project.new_problem(),
                have=self._have(),
                extension=self._cfg.extension,
            )
        )
        self._refresh()
        return {"ok": True, "path": self._rel(res["path"]), "namespace": "", "commit": res["commit"], "sha256": res["sha256"]}

    def _have(self) -> list[str]:
        """The components the app has, for a bundle that needs some."""
        return [c.name for cf in self._project.compiled_files.values() for c in cf.components]

    def ui_add(self, req: Request) -> dict[str, Any]:
        from .ui.kit import UiKit

        data = _Fields(req)
        name, force = data.text("name").strip(), data.flag("force")
        if not name:
            raise StudioError("Component name is required", 400)
        path = self._ui_errors(
            lambda: UiKit.add(name, self._components_dir(), overwrite=force, problem=self._project.new_problem(), extension=self._cfg.extension)
        )
        self._refresh()
        return {"ok": True, "path": self._rel(path), "namespace": ""}

    def ui_crud(self, req: Request) -> dict[str, Any]:
        from .scaffold import generate_crud

        self._boot()
        data = _Fields(req)
        model, fields = data.text("model").strip(), data.text("fields").strip()
        virtual, auth, force = data.flag("virtual"), data.flag("auth"), data.flag("force")
        if not model:
            raise StudioError("Model or table name is required", 400)
        if self._cfg.pages_path is None:
            raise StudioError('This app has no pages folder ("pages" in lyn.json)', 400)
        self._need_db()
        res = self._ui_errors(
            lambda: generate_crud(
                self._project,
                model,
                fields=fields or None,
                virtual=virtual,
                guard=None if auth else "",
                accounts_open=False,
                overwrite=force,
            )
        )
        self._refresh()
        return {
            "ok": True,
            "path": self._rel(res["path"]),
            "component": res["component"],
            "table": res["table"],
            "route": res["route"],
            "mode": ("VirtualList" if virtual else "Paginated DataTable")
            + (", for admins" if res["guard"] == '@auth("admin")' else ", for signed-in people" if res["guard"] else ", open to everybody")
            + (f"; {self._rel(res['migration'])} made its table" if res["migration"] else ""),
        }

    def ui_export(self, req: Request) -> dict[str, Any]:
        from .ui.kit import UiKit

        data = _Fields(req)
        rel = data.text("file").strip().lstrip("/\\")
        if not rel or ".." in rel.replace("\\", "/").split("/"):
            raise StudioError("Name a source file of this project", 400)
        if rel not in self._project_files():
            raise StudioError("Only source files (.lynpy, .lpy) inside configured project sources can be exported", 404)
        meta: dict[str, Any] = {k: v for k in ("name", "version", "author", "description") if (v := data.text(k).strip())}
        tags = [t.strip() for t in data.text("tags").split(",") if t.strip()]
        if tags:
            meta["tags"] = tags
        bundle = self._ui_errors(lambda: UiKit.export(os.path.join(self._cfg.root, rel), None, meta, project=self._project))
        return {"ok": True, "bundle": bundle}

    def ui_install(self, req: Request) -> dict[str, Any]:
        from .ui.kit import UiKit

        data = _Fields(req)
        raw, force = data.text("bundle"), data.flag("force")
        if not raw.strip():
            raise StudioError("Paste a .lyn-ui.json bundle to install", 400)
        if not raw.strip().startswith("{"):
            # The CLI accepts a path; Studio takes only the JSON, never a file on this machine
            raise StudioError("Paste the bundle's JSON, not a path", 400)
        path = self._ui_errors(
            lambda: UiKit.install(
                raw, self._components_dir(), overwrite=force, problem=self._project.new_problem(), have=self._have(), extension=self._cfg.extension
            )
        )
        self._refresh()
        return {"ok": True, "path": self._rel(path), "namespace": ""}
