"""Zero-dependency native SQLite3 database layer + pluggable DB-API 2.0 adapter,
fluent Query Builder, lightweight Model base class with automatic LiveHub tracking/broadcasts,
and forward-only SQL schema Migrator.
"""

from __future__ import annotations

import logging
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
# A statement that opens a transaction itself (`BEGIN`, `BEGIN IMMEDIATE`, `SAVEPOINT x`, `START TRANSACTION`)
_OPENS_TX_RE = re.compile(r"^\s*(BEGIN|SAVEPOINT|START\s+TRANSACTION)\b", re.IGNORECASE)
# A statement that ends a transaction by throwing its work away (`ROLLBACK`, not `ROLLBACK TO SAVEPOINT x`)
_ROLLBACK_RE = re.compile(r"^\s*ROLLBACK\b(?!\s+(TRANSACTION\s+)?TO\b)", re.IGNORECASE)

log = logging.getLogger("lyn.db")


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
        # Open transaction() blocks: 1 for the outermost, +1 for each nested one (a SAVEPOINT on SQLite)
        self._tx_depth: int = 0
        # after_commit() callbacks, one list per open transaction() level
        self._after_commit: list[list[Callable[[], Any]]] = []
        # after_commit() callbacks registered in a transaction begun with a raw `BEGIN` on this connection
        self._raw_tx_callbacks: list[Callable[[], Any]] = []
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
        return int(self._run(sql, params, "lastrowid"))

    def execute_rowcount(self, sql: str, params: list[Any] | tuple[Any, ...] = ()) -> int:
        return int(self._run(sql, params, "rowcount"))

    def _run(self, sql: str, params: list[Any] | tuple[Any, ...], result: str) -> int:
        with self._lock:
            was_open = self._driver_in_transaction()
            if self.native is not None:
                cur = self.native.cursor()
                cur.execute(sql, tuple(params))
                # Inside transaction() the commit waits for the end of the block, so the block stays atomic.
                if self._should_commit(sql, was_open) and hasattr(self.native, "commit"):
                    self.native.commit()
            else:
                conn = self._ensure_sqlite()
                cur = conn.execute(sql, tuple(params))
                if self._should_commit(sql, was_open):
                    conn.commit()
            value = int(getattr(cur, result, 0) or 0)
            if was_open and self._tx_depth == 0 and not self._driver_in_transaction():
                # This statement ended a transaction begun with a raw `BEGIN`: its after_commit() callbacks run now,
                # unless it was a ROLLBACK
                callbacks, self._raw_tx_callbacks = self._raw_tx_callbacks, []
                if not _ROLLBACK_RE.match(sql):
                    self._run_callbacks(callbacks)
            return value

    def _should_commit(self, sql: str, was_open: bool) -> bool:
        """Whether a statement run outside transaction() is committed at once (autocommit).

        Not inside transaction(), and not in a transaction begun with a raw `BEGIN` on this connection (nor the
        `BEGIN` itself), which the caller ends with its own COMMIT or ROLLBACK. A driver that doesn't say whether a
        transaction is open (`in_transaction`) keeps committing after every statement.
        """
        if self._tx_depth > 0 or was_open:
            return False
        return not (self._driver_reports_transactions() and _OPENS_TX_RE.match(sql))

    def _driver_reports_transactions(self) -> bool:
        target = self.native if self.native is not None else self._conn
        return target is not None and isinstance(getattr(target, "in_transaction", None), bool)

    def _driver_in_transaction(self) -> bool:
        """The driver's own flag: True in a transaction begun on the connection directly, too (`in_transaction`,
        as sqlite3 has it). False for a driver without one."""
        target = self.native if self.native is not None else self._conn
        return target is not None and getattr(target, "in_transaction", False) is True

    def in_transaction(self) -> bool:
        """Whether a transaction is open: a transaction() block (at any nesting level), or one begun on the
        connection directly with `BEGIN` (when the driver reports it, as sqlite3 does).

        Lyn's own depth is checked first: the driver's flag alone can miss a transaction Lyn began itself.
        """
        return self._tx_depth > 0 or self._driver_in_transaction()

    def transaction_level(self) -> int:
        """How many transaction() blocks are open: 0 outside one, 2 inside a nested one."""
        return self._tx_depth

    def after_commit(self, callback: Callable[[], Any]) -> None:
        """Runs `callback` once the open transaction commits, or at once outside a transaction.

        Inside transaction() it runs after the outermost block commits; if the block it was registered in rolls
        back (a nested block: its SAVEPOINT), it never runs. In a transaction begun with a raw `BEGIN` on this
        connection it runs when a later statement here ends that transaction, and not after a ROLLBACK. A failing
        callback is logged and doesn't stop the others: the transaction has already committed.
        """
        with self._lock:
            if self._tx_depth > 0:
                self._after_commit[-1].append(callback)
                return
            if self._driver_in_transaction():
                self._raw_tx_callbacks.append(callback)
                return
        self._run_callbacks([callback])

    @staticmethod
    def _run_callbacks(callbacks: list[Callable[[], Any]]) -> None:
        for cb in callbacks:
            try:
                cb()
            except Exception:
                log.exception("Lyn Db after_commit callback failed")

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
        """Runs the block in a transaction: COMMIT at the end, ROLLBACK if it raises.

        A nested block is a SAVEPOINT on SQLite, so its own failure rolls back only its writes. On a DB-API
        (`native`) connection a nested block is part of the outer transaction, which commits or rolls back as a
        whole. after_commit() callbacks run once the outermost block has committed.
        """
        with self._lock:
            if self.native is not None:
                if self._tx_depth > 0:
                    # Nested block: part of the outer transaction, which commits or rolls back as a whole, so its
                    # callbacks wait for the outer block whether or not it raised.
                    self._enter_level()
                    try:
                        yield self
                    finally:
                        self._leave_level(keep=True)
                    return
                self._enter_level()
                committed = False
                try:
                    yield self
                    if hasattr(self.native, "commit"):
                        self.native.commit()
                    committed = True
                except BaseException:
                    if hasattr(self.native, "rollback"):
                        self.native.rollback()
                    raise
                finally:
                    callbacks = self._leave_level(keep=False)
                if committed:
                    self._run_callbacks(callbacks)
                return

            conn = self._ensure_sqlite()
            if self._tx_depth > 0 or self._driver_in_transaction():
                yield from self._savepoint(conn)
                return
            prev_iso = conn.isolation_level
            conn.isolation_level = None
            self._enter_level()
            committed = False
            try:
                conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
                yield self
                conn.execute("COMMIT")
                committed = True
            except BaseException:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise
            finally:
                callbacks = self._leave_level(keep=False)
                conn.isolation_level = prev_iso
            if committed:
                self._run_callbacks(callbacks)

    def _savepoint(self, conn: sqlite3.Connection) -> Iterator[Connection]:
        """A nested transaction() on SQLite: inside another block, or in a transaction begun with a raw `BEGIN`."""
        # isolation_level is left alone: setting it commits an open transaction on older Pythons, and sqlite3 runs
        # SAVEPOINT / RELEASE as written either way
        name = f"lyn_sp_{self._tx_depth + 1}"
        conn.execute(f"SAVEPOINT {name}")
        self._enter_level()
        try:
            yield self
        except BaseException:
            self._leave_level(keep=False)  # its writes are undone, so its callbacks never run
            try:
                conn.execute(f"ROLLBACK TO SAVEPOINT {name}")
                conn.execute(f"RELEASE SAVEPOINT {name}")
            except Exception:
                pass
            raise
        conn.execute(f"RELEASE SAVEPOINT {name}")
        callbacks = self._leave_level(keep=False)
        # Released: its callbacks now wait for the transaction around it
        if self._tx_depth > 0:
            self._after_commit[-1].extend(callbacks)
        elif self._driver_in_transaction():
            self._raw_tx_callbacks.extend(callbacks)
        else:
            self._run_callbacks(callbacks)

    def _enter_level(self) -> None:
        self._tx_depth += 1
        self._after_commit.append([])

    def _leave_level(self, *, keep: bool) -> list[Callable[[], Any]]:
        """Closes the innermost level and returns its callbacks; `keep` hands them to the level around it."""
        self._tx_depth -= 1
        callbacks = self._after_commit.pop() if self._after_commit else []
        if keep and self._after_commit:
            self._after_commit[-1].extend(callbacks)
            return []
        return callbacks

    def table(self, name: str) -> Query:
        return Query(self, str(name))

    def quote_ident(self, name: str) -> str:
        return f'"{_IDENT_RE.sub("", str(name))}"'

    def close(self) -> None:
        with self._lock:
            self._raw_tx_callbacks = []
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
        if not cls.live_channel:
            return
        channel, payload = cls.live_channel, {"action": action, "id": row_id}
        # Inside a transaction the write isn't visible yet (and may roll back): notify once it has committed
        Db.connection(cls.connection_name).after_commit(lambda: LiveHub.notify(channel, payload))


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
    def in_transaction(cls, name: str = "default") -> bool:
        """Whether a transaction is open on the connection (see Connection.in_transaction)."""
        key = str(name)
        conn = cls._connections.get(key)
        return conn is not None and conn.in_transaction()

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
