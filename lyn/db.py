"""Zero-dependency native SQLite3 database layer + pluggable DB-API 2.0 adapter,
fluent Query Builder, lightweight Model base class with automatic LiveHub tracking/broadcasts,
and forward-only SQL schema Migrator.
"""

from __future__ import annotations

import os
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Callable, Iterator

from .runtime.live_hub import LiveHub

_IDENT_RE = re.compile(r"[^A-Za-z0-9_]")
_ALLOWED_OPS = frozenset({"=", "!=", "<>", "<", "<=", ">", ">=", "LIKE", "IN"})
_MISSING = object()


class DbError(Exception):
    """Raised on database configuration or execution errors."""


class Connection:
    def __init__(
        self,
        *,
        path: str = ":memory:",
        wal: bool = False,
        native: Any = None,
    ) -> None:
        self.path = str(path)
        self.wal = bool(wal)
        self.native = native
        self._conn: sqlite3.Connection | None = None
        self._in_tx: bool = False
        self._lock = threading.RLock()
        if native is None and self.path != ":memory:":
            parent = os.path.dirname(os.path.abspath(self.path))
            if parent:
                os.makedirs(parent, exist_ok=True)

    def _ensure_sqlite(self) -> sqlite3.Connection:
        if self._conn is None:
            self._conn = sqlite3.connect(self.path, check_same_thread=False)
            self._conn.row_factory = sqlite3.Row
            if self.wal and self.path != ":memory:":
                self._conn.execute("PRAGMA journal_mode = WAL;")
        return self._conn

    def execute(self, sql: str, params: list[Any] | tuple[Any, ...] = ()) -> int:
        with self._lock:
            if self.native is not None:
                cur = self.native.cursor()
                cur.execute(sql, tuple(params))
                # Inside transaction() the commit waits for the end of the block, so the block stays atomic.
                if not self._in_tx and hasattr(self.native, "commit"):
                    self.native.commit()
                return int(getattr(cur, "lastrowid", 0) or 0)

            conn = self._ensure_sqlite()
            cur = conn.execute(sql, tuple(params))
            if not self._in_tx:
                conn.commit()
            return int(cur.lastrowid or 0)

    def execute_rowcount(self, sql: str, params: list[Any] | tuple[Any, ...] = ()) -> int:
        with self._lock:
            if self.native is not None:
                cur = self.native.cursor()
                cur.execute(sql, tuple(params))
                if not self._in_tx and hasattr(self.native, "commit"):
                    self.native.commit()
                return int(getattr(cur, "rowcount", 0) or 0)

            conn = self._ensure_sqlite()
            cur = conn.execute(sql, tuple(params))
            if not self._in_tx:
                conn.commit()
            return int(cur.rowcount or 0)

    def has_table(self, name: str) -> bool:
        clean = _IDENT_RE.sub("", str(name))
        if not clean:
            return False
        with self._lock:
            if self.native is None:
                row = self.query_one(
                    "SELECT 1 AS ok FROM sqlite_master WHERE type = 'table' AND name = ?",
                    (clean,),
                )
                return row is not None
            try:
                cur = self.native.cursor()
                cur.execute(f"SELECT 1 FROM {self.quote_ident(clean)} LIMIT 0")
                cur.fetchall()
                return True
            except Exception:
                return False

    def columns(self, name: str) -> list[dict[str, Any]]:
        clean = _IDENT_RE.sub("", str(name))
        if not clean:
            return []
        with self._lock:
            if self.native is None:
                rows = self.query(f"PRAGMA table_info({self.quote_ident(clean)})")
                return [{"name": str(r.get("name", "")), "type": str(r.get("type", ""))} for r in rows]
            try:
                cur = self.native.cursor()
                cur.execute(f"SELECT * FROM {self.quote_ident(clean)} LIMIT 0")
                return [{"name": str(d[0]), "type": ""} for d in (cur.description or [])]
            except Exception:
                return []

    def query(self, sql: str, params: list[Any] | tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        with self._lock:
            if self.native is not None:
                cur = self.native.cursor()
                cur.execute(sql, tuple(params))
                cols = [d[0] for d in (cur.description or [])]
                return [dict(zip(cols, row)) for row in cur.fetchall()]

            conn = self._ensure_sqlite()
            cur = conn.execute(sql, tuple(params))
            return [dict(row) for row in cur.fetchall()]

    def query_one(self, sql: str, params: list[Any] | tuple[Any, ...] = ()) -> dict[str, Any] | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    @contextmanager
    def transaction(self, *, immediate: bool = False) -> Iterator[Connection]:
        with self._lock:
            if self.native is not None:
                if self._in_tx:
                    # Nested block: part of the outer transaction, which commits or rolls back as a whole.
                    yield self
                    return
                self._in_tx = True
                try:
                    yield self
                    if hasattr(self.native, "commit"):
                        self.native.commit()
                except BaseException:
                    if hasattr(self.native, "rollback"):
                        self.native.rollback()
                    raise
                finally:
                    self._in_tx = False
                return

            conn = self._ensure_sqlite()
            prev_iso = conn.isolation_level
            conn.isolation_level = None
            self._in_tx = True
            try:
                conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
                yield self
                conn.execute("COMMIT")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise
            finally:
                self._in_tx = False
                conn.isolation_level = prev_iso

    def table(self, name: str) -> Query:
        return Query(self, str(name))

    def quote_ident(self, name: str) -> str:
        return f'"{_IDENT_RE.sub("", str(name))}"'

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None


class Query:
    def __init__(self, conn: Connection, table: str) -> None:
        self._conn = conn
        self._table = table
        self._cols: list[str] = ["*"]
        self._wheres: list[str] = []
        self._params: list[Any] = []
        self._orders: list[str] = []
        self._limit_val: int | None = None
        self._offset_val: int | None = None

    def select(self, *cols: str) -> Query:
        flat: list[str] = []
        for c in cols:
            if isinstance(c, (list, tuple)):
                flat.extend(str(x) for x in c)
            else:
                flat.append(str(c))
        if flat:
            self._cols = flat
        return self

    def where(self, col: str, op_or_val: Any, val: Any = _MISSING) -> Query:
        qcol = self._conn.quote_ident(col)
        if val is _MISSING:
            self._wheres.append(f"{qcol} = ?")
            self._params.append(op_or_val)
        else:
            op = str(op_or_val).upper()
            if op not in _ALLOWED_OPS:
                op = "="
            if op == "IN" and isinstance(val, (list, tuple)):
                if not val:
                    self._wheres.append("1 = 0")
                else:
                    qs = ", ".join("?" for _ in val)
                    self._wheres.append(f"{qcol} IN ({qs})")
                    self._params.extend(val)
            else:
                self._wheres.append(f"{qcol} {op} ?")
                self._params.append(val)
        return self

    def where_in(self, col: str, values: list[Any] | tuple[Any, ...]) -> Query:
        return self.where(col, "IN", list(values))

    def order_by(self, col: str, direction: str = "asc") -> Query:
        d = "DESC" if str(direction).upper() == "DESC" else "ASC"
        self._orders.append(f"{self._conn.quote_ident(col)} {d}")
        return self

    def limit(self, n: int) -> Query:
        self._limit_val = int(n)
        return self

    def offset(self, n: int) -> Query:
        self._offset_val = int(n)
        return self

    def get(self) -> list[dict[str, Any]]:
        LiveHub.record_read(self._table)
        return self._conn.query(self._build_select_sql(), self._params)

    def first(self) -> dict[str, Any] | None:
        rows = self.limit(1).get()
        return rows[0] if rows else None

    def count(self) -> int:
        LiveHub.record_read(self._table)
        sql = f"SELECT COUNT(*) AS cnt FROM {self._conn.quote_ident(self._table)}"
        if self._wheres:
            sql += " WHERE " + " AND ".join(self._wheres)
        row = self._conn.query_one(sql, self._params)
        return int(row["cnt"]) if row else 0

    def exists(self) -> bool:
        return self.count() > 0

    def insert(self, attrs: dict[str, Any]) -> int:
        cols = ", ".join(self._conn.quote_ident(k) for k in attrs.keys())
        vals = list(attrs.values())
        qs = ", ".join("?" for _ in vals)
        sql = f"INSERT INTO {self._conn.quote_ident(self._table)} ({cols}) VALUES ({qs})"
        return self._conn.execute(sql, vals)

    def update(self, attrs: dict[str, Any]) -> None:
        sets = ", ".join(f"{self._conn.quote_ident(k)} = ?" for k in attrs.keys())
        sql = f"UPDATE {self._conn.quote_ident(self._table)} SET {sets}"
        if self._wheres:
            sql += " WHERE " + " AND ".join(self._wheres)
        self._conn.execute(sql, list(attrs.values()) + self._params)

    def delete(self) -> int:
        sql = f"DELETE FROM {self._conn.quote_ident(self._table)}"
        if self._wheres:
            sql += " WHERE " + " AND ".join(self._wheres)
        return self._conn.execute_rowcount(sql, self._params)

    def _build_select_sql(self) -> str:
        select_list = ", ".join("*" if c == "*" else self._conn.quote_ident(c) for c in self._cols)
        sql = f"SELECT {select_list} FROM {self._conn.quote_ident(self._table)}"
        if self._wheres:
            sql += " WHERE " + " AND ".join(self._wheres)
        if self._orders:
            sql += " ORDER BY " + ", ".join(self._orders)
        if self._limit_val is not None:
            sql += f" LIMIT {self._limit_val}"
        if self._offset_val is not None:
            sql += f" OFFSET {self._offset_val}"
        return sql


class Model:
    """Lightweight ActiveRecord-style Model with automatic LiveHub read-tracking & mutation broadcasts."""

    table_name: str = ""
    live_channel: str | None = None
    connection_name: str = "default"
    # Columns create()/update_by_id() may write from a dict. Set this (or `guarded`) on every model.
    fillable: tuple[str, ...] | list[str] | None = None
    # Columns create()/update_by_id() never write from a dict. "*" (the default) refuses every column, so a
    # model that sets neither list can't be written from a request by mistake; `guarded = ()` opens it fully.
    guarded: tuple[str, ...] | list[str] = ("*",)

    @classmethod
    def _assignable(cls, attrs: dict[str, Any]) -> dict[str, Any]:
        """`attrs` checked against `fillable` / `guarded`, by the column name each key really writes.

        Keys are compared after the same clean-up `quote_ident` applies, so `" is_admin"` or `"is-admin"` count as
        `is_admin`. A refused key raises DbError rather than being dropped without a word.
        """
        if not isinstance(attrs, dict):
            raise DbError("Model attributes must be a dict")
        guarded = {_IDENT_RE.sub("", str(c)).lower() if c != "*" else "*" for c in (cls.guarded or ())}
        fillable = None if cls.fillable is None else {_IDENT_RE.sub("", str(c)).lower() for c in cls.fillable}
        if fillable is None and "*" in guarded:
            raise DbError(
                f"{cls.__name__} sets neither `fillable` nor `guarded`: list the columns create()/update_by_id() "
                "may write in `fillable` (or set `guarded = ()` to allow every column)"
            )
        out: dict[str, Any] = {}
        seen: set[str] = set()
        for key, val in attrs.items():
            col = _IDENT_RE.sub("", str(key))
            low = col.lower()
            if not col:
                raise DbError(f"Invalid column name {key!r}")
            if low in seen:
                raise DbError(f"Column '{col}' given twice")
            if low in guarded or (fillable is not None and low not in fillable):
                raise DbError(f"Column '{col}' is not mass-assignable on {cls.__name__}")
            seen.add(low)
            out[col] = val
        return out

    @classmethod
    def _table(cls) -> str:
        return cls.table_name or f"{cls.__name__.lower()}s"

    @classmethod
    def query(cls) -> Query:
        return Db.table(cls._table(), connection=cls.connection_name)

    @classmethod
    def all(cls) -> list[dict[str, Any]]:
        if cls.live_channel:
            LiveHub.record_read(cls.live_channel)
        return cls.query().get()

    @classmethod
    def find(cls, row_id: Any) -> dict[str, Any] | None:
        if cls.live_channel:
            LiveHub.record_read(cls.live_channel)
        return cls.query().where("id", row_id).first()

    @classmethod
    def where(cls, col: str, op_or_val: Any, val: Any = _MISSING) -> Query:
        if cls.live_channel:
            LiveHub.record_read(cls.live_channel)
        return cls.query().where(col, op_or_val, val)

    @classmethod
    def create(cls, attrs: dict[str, Any]) -> dict[str, Any]:
        attrs = cls._assignable(attrs)
        row_id = cls.query().insert(attrs)
        cls._broadcast("create", row_id)
        found = cls.find(row_id) if row_id else None
        return found if found is not None else dict(attrs)

    @classmethod
    def update_by_id(cls, row_id: Any, attrs: dict[str, Any]) -> dict[str, Any] | None:
        attrs = cls._assignable(attrs)
        cls.query().where("id", row_id).update(attrs)
        cls._broadcast("update", row_id)
        return cls.find(row_id)

    @classmethod
    def destroy(cls, row_id: Any) -> bool:
        cls.query().where("id", row_id).delete()
        cls._broadcast("delete", row_id)
        return True

    @classmethod
    def _broadcast(cls, action: str, row_id: Any) -> None:
        if cls.live_channel:
            LiveHub.notify(cls.live_channel, {"action": action, "id": row_id})


class Migrator:
    """Forward-only SQL schema migrator tracked in `_lyn_migrations`."""

    def __init__(self, conn: Connection | None = None) -> None:
        self._conn = conn or Db.connection()

    def run(self, migrations: dict[str, str] | list[tuple[str, str]]) -> list[str]:
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS _lyn_migrations (name TEXT PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
        applied = {r["name"] for r in self._conn.query("SELECT name FROM _lyn_migrations")}
        items = migrations.items() if isinstance(migrations, dict) else migrations
        ran: list[str] = []
        for name, sql in items:
            mname = str(name)
            if mname in applied:
                continue
            self._conn.execute(sql)
            now_iso = datetime.now(timezone.utc).isoformat()
            self._conn.execute(
                "INSERT INTO _lyn_migrations (name, applied_at) VALUES (?, ?)",
                (mname, now_iso),
            )
            ran.append(mname)
        return ran


class Db:
    Error = DbError
    Connection = Connection
    Query = Query
    Model = Model
    Migrator = Migrator

    _factories: dict[str, Callable[[], Connection]] = {}
    _connections: dict[str, Connection] = {}

    @classmethod
    def register(cls, factory: Callable[[], Connection], *, name: str = "default") -> None:
        cls._factories[str(name)] = factory
        cls._connections.pop(str(name), None)

    @classmethod
    def connect(
        cls,
        path: str = ":memory:",
        *,
        name: str = "default",
        wal: bool = False,
        native: Any = None,
    ) -> Connection:
        conn = Connection(path=path, wal=wal, native=native)
        cls._connections[str(name)] = conn
        return conn

    @classmethod
    def connection(cls, name: str = "default") -> Connection:
        key = str(name)
        if key in cls._connections:
            return cls._connections[key]
        if key in cls._factories:
            conn = cls._factories[key]()
            cls._connections[key] = conn
            return conn
        raise DbError(f"No Lyn Db connection registered for '{key}'")

    @classmethod
    def has_connection(cls, name: str = "default") -> bool:
        key = str(name)
        return key in cls._connections or key in cls._factories

    @classmethod
    def has_table(cls, table_name: str, *, connection: str = "default") -> bool:
        if not cls.has_connection(connection):
            return False
        try:
            return cls.connection(connection).has_table(table_name)
        except Exception:
            return False

    @classmethod
    def columns(cls, table_name: str, *, connection: str = "default") -> list[dict[str, Any]]:
        if not cls.has_connection(connection):
            return []
        try:
            return cls.connection(connection).columns(table_name)
        except Exception:
            return []

    @classmethod
    def table(cls, table_name: str, *, connection: str = "default") -> Query:
        return cls.connection(connection).table(table_name)

    @classmethod
    def reset(cls) -> None:
        for conn in cls._connections.values():
            try:
                conn.close()
            except Exception:
                pass
        cls._factories = {}
        cls._connections = {}
