"""`Db`: connections to SQLite (the standard library's sqlite3) and, through a DB-API 2.0 driver's own connection
(`native=`), to PostgreSQL and MySQL/MariaDB. The query builder is in query.py, models in model.py, the schema builder
in schema.py and migrations in migrations.py.
"""

from __future__ import annotations

import logging
import os
import re
import sqlite3
import threading
import time
from collections.abc import Mapping
from contextvars import ContextVar
from contextlib import contextmanager
from typing import Any, Callable, Dict, Iterator, List

from . import _dialects
from ._dialects import IDENT_RE as _IDENT_RE
from ._dialects import DbError, tidy_up
from .migrations import Migrator
from .model import Model, belongs_to, has_many, has_one
from .query import Query
from .runtime.live_hub import LiveHub
from .schema import Schema

__all__ = ["Connection", "Db", "DbError", "Migrator", "Model", "Query", "Schema"]

# A statement that opens a transaction itself (`BEGIN`, `BEGIN IMMEDIATE`, `SAVEPOINT x`, `START TRANSACTION`)
_OPENS_TX_RE = re.compile(r"^\s*(BEGIN|SAVEPOINT|START\s+TRANSACTION)\b", re.IGNORECASE)
# A statement that ends a transaction by throwing its work away (`ROLLBACK`, not `ROLLBACK TO SAVEPOINT x`)
_ROLLBACK_RE = re.compile(r"^\s*ROLLBACK\b(?!\s+((TRANSACTION|WORK)\s+)?TO\b)", re.IGNORECASE)
_COMMIT_RE = re.compile(r"^\s*(COMMIT|END)\b", re.IGNORECASE)

log = logging.getLogger("lyn.db")


class QueryLog(List[Dict[str, Any]]):
    """The first queries of a request, for Lyn Studio's profiler, and how many there were and what they took in all. Of long
    statements and values it has the start only: a request may write a thousand files, and the profile must not hold them."""

    KEPT = 50
    LONGEST_SQL = 200_000
    LONGEST_VALUE = 2_000

    def __init__(self) -> None:
        super().__init__()
        self.total = 0
        self.total_ms = 0.0

    def add(self, conn: Connection, sql: str, params: Any, rows: int, ms: float) -> None:
        self.total += 1
        self.total_ms += ms
        if len(self) < self.KEPT:
            self.append(
                {
                    "connection": next((name for name, c in Db._connections.items() if c is conn), "default"),
                    "time": time.time(),
                    "sql": str(sql)[: self.LONGEST_SQL],
                    "bindings": [self._shortened(v) for v in params or ()],
                    "rows": int(rows) if isinstance(rows, int) and rows >= 0 else 0,
                    "durationMs": round(ms, 3),
                }
            )

    def _shortened(self, value: Any) -> Any:
        if isinstance(value, (bytes, bytearray, memoryview)) and len(value) > self.LONGEST_VALUE:
            return f"({value.nbytes if isinstance(value, memoryview) else len(value)} bytes)"
        return value[: self.LONGEST_VALUE] if isinstance(value, str) else value


# A log while one records the queries of the request being handled, else None
_query_log: ContextVar[QueryLog | None] = ContextVar("lyn_query_log", default=None)
# The connection that stands in for the default one (Db.as_default)
_default_is: ContextVar[str | None] = ContextVar("lyn_default_connection", default=None)


def record_queries() -> Any:
    """Starts recording this context's queries (Studio's profiler); returns the token for stop_recording()."""
    return _query_log.set(QueryLog())


def recorded_queries() -> QueryLog:
    return _query_log.get() or QueryLog()


def stop_recording(token: Any) -> None:
    _query_log.reset(token)


def _log_query(conn: Connection, sql: str, params: Any, rows: int, started: float) -> None:
    found = _query_log.get()
    if found is not None:
        found.add(conn, sql, params, rows, (time.perf_counter() - started) * 1000.0)


class LiveNotice:
    """An after_commit() callback that only tells open pages that something changed: it may run without need, but not be
    lost."""

    # Of more in one transaction, only the last of each channel is told: an import of 100,000 rows isn't 100,000 events
    MOST = 1000

    def __init__(self, channel: str, tell: Callable[[], Any]) -> None:
        self.channel = channel
        self._tell = tell

    @classmethod
    def fewer(cls, callbacks: list[Callable[[], Any]]) -> list[Callable[[], Any]]:
        notices = [i for i, cb in enumerate(callbacks) if isinstance(cb, cls)]
        last = {callbacks[i].channel: i for i in notices}  # type: ignore[attr-defined]
        left_out = {i for i in notices[cls.MOST :] if last[callbacks[i].channel] != i}  # type: ignore[attr-defined]
        return [cb for i, cb in enumerate(callbacks) if i not in left_out] if left_out else callbacks

    def __call__(self) -> None:
        self._tell()


class Connection:
    def __init__(
        self,
        *,
        path: str = ":memory:",
        wal: bool = False,
        native: Any = None,
        dialect: str | None = None,
        paramstyle: str | None = None,
        foreign_keys: bool = False,
    ) -> None:
        """`native`: an open connection of a DB-API driver (psycopg, pymysql...). Its dialect ("postgres", "mysql",
        "sqlite") and placeholder style are told from the driver; pass them for a wrapper. `foreign_keys`: SQLite
        checks REFERENCES, and runs ON DELETE CASCADE, only on a connection that asks for it."""
        self.path = str(path)
        self.wal = bool(wal)
        self.foreign_keys = bool(foreign_keys)
        self.native = native
        found, style = _dialects.detect(native) if native is not None else ("sqlite", "qmark")
        self.dialect = _dialects.dialect_name(dialect) if dialect else found
        if paramstyle is None and dialect and self.dialect != found:
            style = "qmark" if self.dialect == "sqlite" else "format"
        self.paramstyle = str(paramstyle or style)
        self._conn: sqlite3.Connection | None = None
        # Open transaction() blocks: 1 for the outermost, +1 for each nested one (a SAVEPOINT)
        self._tx_depth: int = 0
        # after_commit() callbacks, one list per open transaction() level
        self._after_commit: list[list[Callable[[], Any]]] = []
        # after_commit() callbacks registered in a transaction begun with a raw `BEGIN` on this connection
        self._raw_tx_callbacks: list[Callable[[], Any]] = []
        # Callbacks that wait for the end of the transaction here, whichever end it has (see after_transaction)
        self._at_end: list[Callable[[], Any]] = []
        # On Postgres and MySQL: a raw `BEGIN` ran here and no COMMIT or ROLLBACK since (their drivers have no
        # `in_transaction`)
        self._raw_tx_open = False
        # Tables written in the open transaction, whose live channels hear of it once it commits
        self._changed_tables: list[set[str]] = []
        self._lock = threading.RLock()
        if native is None and self.path != ":memory:":
            parent = os.path.dirname(os.path.abspath(self.path))
            if parent:
                os.makedirs(parent, exist_ok=True)

    def __del__(self) -> None:
        """One that nothing uses any more, as when a bootstrap file that runs again connects anew, closes its file."""
        conn = getattr(self, "_conn", None)
        if conn is not None:
            conn.close()

    @property
    def _is_server(self) -> bool:
        """PostgreSQL or MySQL, through a driver this class knows how to run transactions on."""
        return self.native is not None and self.dialect != "sqlite"

    # Seconds a new connection waits for others to let it turn on SQLite's WAL
    WAL_WAIT = 2.0

    def _ensure_sqlite(self) -> sqlite3.Connection:
        if self._conn is None:
            conn = sqlite3.connect(self.path, check_same_thread=False)
            try:
                conn.row_factory = sqlite3.Row
                if self.foreign_keys:
                    conn.execute("PRAGMA foreign_keys = ON;")
                if self.wal and self.path != ":memory:":
                    self._turn_on_wal(conn)
            except BaseException:
                conn.close()  # (kept, it would go on without what it was asked for)
                raise
            self._conn = conn
        return self._conn

    def _turn_on_wal(self, conn: sqlite3.Connection) -> None:
        """The file itself remembers WAL, so one process that opens it is enough, and one that can't works as well."""
        until = time.monotonic() + self.WAL_WAIT
        while True:
            try:
                conn.execute("PRAGMA journal_mode = WAL;")
                return
            except sqlite3.OperationalError as exc:  # locked by another process (SQLite doesn't wait for this one), or read-only
                if "locked" not in str(exc) or time.monotonic() >= until:
                    log.warning("%s is used without WAL: %s", os.path.basename(self.path), exc)
                    return
            time.sleep(0.02)

    def execute(self, sql: str, params: list[Any] | tuple[Any, ...] = ()) -> int:
        return self._execute(sql, params)

    def _execute(self, sql: str, params: list[Any] | tuple[Any, ...], id_of_added: bool = False) -> int:
        """`id_of_added`: 0 when no row was added (a trigger that left it out), where SQLite tells the last one's id."""
        started = time.perf_counter()
        counted: list[int] = []

        def result(cur: Any) -> Any:
            counted.append(getattr(cur, "rowcount", 0) or 0)
            return 0 if id_of_added and counted[0] == 0 else getattr(cur, "lastrowid", 0)

        value = int(self._run(sql, params, result) or 0)
        _log_query(self, sql, params, counted[0] if counted else 0, started)
        return value

    def execute_rowcount(self, sql: str, params: list[Any] | tuple[Any, ...] = ()) -> int:
        started = time.perf_counter()
        value = int(self._run(sql, params, lambda cur: getattr(cur, "rowcount", 0)) or 0)
        _log_query(self, sql, params, value, started)
        return value

    def insert(self, sql: str, params: list[Any] | tuple[Any, ...] = ()) -> Any:
        """Runs an INSERT of one row and returns the id the database gave it: 0 when the table has none, or when a trigger
        left the row out."""
        if not (self._is_server and self.dialect == "postgres"):
            return self._execute(sql, params, id_of_added=True)

        def new_id(cur: Any) -> Any:
            rows = self._rows(cur)
            return (rows[0].get("id") if rows else None) or 0

        started = time.perf_counter()
        value = self._run(f"{sql} RETURNING *", params, new_id)
        _log_query(self, sql, params, 1, started)
        return value

    def _run(self, sql: str, params: list[Any] | tuple[Any, ...], result: Callable[[Any], Any]) -> Any:
        with self._lock:
            self.run_ended_callbacks()
            was_open = self._driver_in_transaction()
            driver = self.native if self.native is not None else self._ensure_sqlite()
            try:
                if self.native is not None:
                    cur = self._native_execute(sql, params)
                else:
                    cur = driver.execute(sql, tuple(params))
                value = result(cur)
                # Inside transaction() the commit waits for the end of the block, so the block stays atomic.
                if self._should_commit(sql, was_open) and hasattr(driver, "commit"):
                    driver.commit()
            except BaseException:
                if self._tx_depth == 0 and not was_open and (self._is_server or self._driver_in_transaction()):
                    # The driver began a transaction for this statement. Left open, it would hold what is written next, and
                    # lose it at the end; and Postgres refuses every further statement until it is over
                    tidy_up("a refused statement", driver.rollback)
                raise
            if self._is_server and self._tx_depth == 0:
                if _OPENS_TX_RE.match(sql):
                    self._raw_tx_open = True
                elif _COMMIT_RE.match(sql) or _ROLLBACK_RE.match(sql):
                    self._raw_tx_open = False
            if was_open and self._tx_depth == 0 and not self._driver_in_transaction():
                # This statement ended a transaction begun with a raw `BEGIN`: its after_commit() callbacks run now,
                # unless it was a ROLLBACK
                callbacks, self._raw_tx_callbacks = self._raw_tx_callbacks, []
                if not _ROLLBACK_RE.match(sql):
                    self._run_callbacks(callbacks)
                self._run_at_end()
            return value

    def run_ended_callbacks(self) -> None:
        """For a transaction that was begun and ended on the driver itself, where nobody tells Lyn: tells the open pages.
        (Also after a rollback there, which can't be told from a commit; so other after_commit() callbacks don't run.)"""
        if not (self._raw_tx_callbacks or self._at_end):
            return
        if not self._lock.acquire(blocking=False):
            return  # (another thread is in a transaction here; whoever asks next does it)
        try:
            if self._tx_depth > 0 or self._driver_in_transaction():
                return
            callbacks, self._raw_tx_callbacks = self._raw_tx_callbacks, []
            self._run_callbacks([cb for cb in callbacks if isinstance(cb, LiveNotice)])
            self._run_at_end()
        finally:
            self._lock.release()

    def end_left_open(self, what: str) -> None:
        if not self._lock.acquire(blocking=False):
            return  # (it is another thread's, which goes on)
        try:
            if self._tx_depth == 0 and self._driver_in_transaction():
                log.error("%s left a transaction open: what it wrote there is rolled back", what)
                tidy_up(what, lambda: self.execute("ROLLBACK"))
        finally:
            self._lock.release()

    def after_transaction(self, callback: Callable[[], Any]) -> None:
        """Runs `callback` when no transaction is open here any more, whether it was committed or not; at once outside one."""
        with self._lock:
            if self.in_transaction():
                self._at_end.append(callback)
                return
        self._run_callbacks([callback])

    def _run_at_end(self) -> None:
        if self._at_end and not self.in_transaction():
            callbacks, self._at_end = self._at_end, []
            self._run_callbacks(callbacks)

    def _native_execute(self, sql: str, params: list[Any] | tuple[Any, ...]) -> Any:
        cur = self.native.cursor()
        if not self._is_server:
            # (an unknown driver is called as SQLite's: `?`, and always with parameters)
            cur.execute(_dialects.placeholders(sql, self.dialect, self.paramstyle) if params else sql, tuple(params))
            return cur
        if params:
            cur.execute(_dialects.placeholders(sql, self.dialect, self.paramstyle), tuple(params))
        else:
            cur.execute(_dialects.placeholders(sql, self.dialect, "none"))
        return cur

    @staticmethod
    def _rows(cur: Any) -> list[dict[str, Any]]:
        if not cur.description:
            return []
        cols = [d[0] for d in cur.description]
        return [dict(row) if isinstance(row, Mapping) else dict(zip(cols, row)) for row in cur.fetchall()]

    def _should_commit(self, sql: str, was_open: bool) -> bool:
        """Whether a statement run outside transaction() is committed at once (autocommit).

        Not inside transaction(), and not in a transaction begun with a raw `BEGIN` on this connection (nor the
        `BEGIN` itself), which the caller ends with its own COMMIT or ROLLBACK. An unknown driver that doesn't say
        whether a transaction is open (`in_transaction`) keeps committing after every statement.
        """
        if self._tx_depth > 0 or was_open:
            return False
        return not (self._driver_reports_transactions() and _OPENS_TX_RE.match(sql))

    def _driver_reports_transactions(self) -> bool:
        target = self.native if self.native is not None else self._conn
        return self._is_server or (target is not None and isinstance(getattr(target, "in_transaction", None), bool))

    def _driver_in_transaction(self) -> bool:
        """The driver's own flag: True in a transaction begun on the connection directly, too (`in_transaction`,
        as sqlite3 has it). On Postgres and MySQL, whether a raw `BEGIN` ran here."""
        if self._is_server:
            return self._raw_tx_open
        target = self.native if self.native is not None else self._conn
        return target is not None and getattr(target, "in_transaction", False) is True

    def _driver_autocommit(self) -> bool:
        get = getattr(self.native, "get_autocommit", None)
        value = get() if callable(get) else getattr(self.native, "autocommit", False)
        return value is True or value == 1 and isinstance(value, int)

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

    def table_changed(self, table: str) -> None:
        """Tells the live() subscribers of the channel named after a table that its rows changed: once the open
        transaction has committed, once for each table, and only when the app registered that channel. (The query
        builder calls it after every write.)"""
        if table.startswith("_lyn_") or not LiveHub.has_channel(table):
            return  # (the framework's own tables never: live events are kept in one)
        with self._lock:
            if self._tx_depth > 0:
                pending = self._changed_tables[-1]
                if table in pending:
                    return
                pending.add(table)
        self.after_commit(LiveNotice(table, lambda: LiveHub.notify_written(table, self)))

    @staticmethod
    def _run_callbacks(callbacks: list[Callable[[], Any]]) -> None:
        for cb in LiveNotice.fewer(callbacks):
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
            if self._is_server:
                schema = "current_schema()" if self.dialect == "postgres" else "database()"
                sql = f"SELECT 1 AS ok FROM information_schema.tables WHERE table_schema = {schema} AND table_name = ?"
                return bool(self.query(sql, (clean,)))
            try:
                cur = self.native.cursor()
                cur.execute(f"SELECT 1 FROM {self.quote_ident(clean)} LIMIT 0")
                cur.fetchall()
                return True
            except Exception as exc:
                self._still_answers(exc)
                return False

    def tables(self) -> list[str]:
        """The names of the tables, SQLite's own left out (none for a driver that can't tell)."""
        sql = "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT GLOB 'sqlite_*' ORDER BY name"
        if self._is_server:
            schema = "current_schema()" if self.dialect == "postgres" else "database()"
            sql = (
                "SELECT table_name AS name FROM information_schema.tables "
                f"WHERE table_schema = {schema} AND table_type = 'BASE TABLE' ORDER BY table_name"
            )
        try:
            return [str(r["name"]) for r in self.query(sql)]
        except Exception:
            if self._is_server or self.native is None:
                raise
            return []

    def columns(self, name: str) -> list[dict[str, Any]]:
        clean = _IDENT_RE.sub("", str(name))
        if not clean:
            return []
        with self._lock:
            if self.native is None:
                rows = self.query(f"PRAGMA table_info({self.quote_ident(clean)})")
                return [{"name": str(r.get("name", "")), "type": str(r.get("type", ""))} for r in rows]
            if self._is_server:
                schema = "current_schema()" if self.dialect == "postgres" else "database()"
                rows = self.query(
                    "SELECT column_name AS name, data_type AS type FROM information_schema.columns "
                    f"WHERE table_schema = {schema} AND table_name = ? ORDER BY ordinal_position",
                    (clean,),
                )
                return [{"name": str(r["name"]), "type": str(r["type"])} for r in rows]
            try:
                cur = self.native.cursor()
                cur.execute(f"SELECT * FROM {self.quote_ident(clean)} LIMIT 0")
                return [{"name": str(d[0]), "type": ""} for d in (cur.description or [])]
            except Exception as exc:
                self._still_answers(exc)
                return []

    def _still_answers(self, error: Exception) -> None:
        """After a failed look at a table on a driver Lyn doesn't know: raises `error` when nothing else gets an answer either.
        The table isn't missing then; the database is away."""
        for sql in ("SELECT 1", "SELECT 1 FROM dual"):
            try:
                cur = self.native.cursor()
                cur.execute(sql)
                cur.fetchall()
                return
            except Exception:
                continue
        raise error

    def query(self, sql: str, params: list[Any] | tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        started = time.perf_counter()
        rows = self._query(sql, params)
        _log_query(self, sql, params, len(rows), started)
        return rows

    def _query(self, sql: str, params: list[Any] | tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        # Outside a transaction, its own end too: `INSERT ... RETURNING` writes. And a driver that opens one for a SELECT
        # would keep it open, and MySQL would go on reading the rows as they were then
        if self.native is not None:
            return self._run(sql, params, self._rows)
        return self._run(sql, params, lambda cur: [dict(row) for row in cur.fetchall()])

    def query_one(self, sql: str, params: list[Any] | tuple[Any, ...] = ()) -> dict[str, Any] | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    @contextmanager
    def transaction(self, *, immediate: bool = False) -> Iterator[Connection]:
        """Runs the block in a transaction: COMMIT at the end, ROLLBACK if it raises.

        A nested block is a SAVEPOINT, so its own failure rolls back only its writes (on a `native` connection of
        an unknown driver it is part of the outer transaction instead). after_commit() callbacks run once the
        outermost block has committed. `immediate` takes SQLite's write lock at once.
        """
        with self._lock:
            self.run_ended_callbacks()
            try:
                yield from self._transaction(immediate)
            finally:
                self._run_at_end()

    def _transaction(self, immediate: bool) -> Iterator[Connection]:
        with self._lock:
            if self._is_server:
                yield from self._server_transaction()
                return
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
                        tidy_up("a failed transaction", self.native.rollback)
                    raise
                finally:
                    callbacks = self._leave_level(keep=False)
                if committed:
                    self._run_callbacks(callbacks)
                return

            conn = self._ensure_sqlite()
            if self._tx_depth > 0 or self._driver_in_transaction():
                yield from self._savepoint(conn.execute)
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
                if self._driver_in_transaction():  # (SQLite ends one itself after some errors)
                    tidy_up("a failed transaction", lambda: conn.execute("ROLLBACK"))
                raise
            finally:
                callbacks = self._leave_level(keep=False)
                conn.isolation_level = prev_iso
            if committed:
                self._run_callbacks(callbacks)

    def _server_transaction(self) -> Iterator[Connection]:
        def run(sql: str) -> None:
            self.native.cursor().execute(sql)

        if self._tx_depth > 0 or self._raw_tx_open:
            yield from self._savepoint(run)
            return
        # A driver in autocommit mode takes BEGIN and COMMIT as statements; another one began with the first statement
        explicit = self._driver_autocommit()
        self._enter_level()
        committed = False
        try:
            if explicit:
                run("BEGIN")
            yield self
            run("COMMIT") if explicit else self.native.commit()
            committed = True
        except BaseException:
            tidy_up("a failed transaction", lambda: run("ROLLBACK") if explicit else self.native.rollback())
            raise
        finally:
            callbacks = self._leave_level(keep=False)
        if committed:
            self._run_callbacks(callbacks)

    def _savepoint(self, run: Callable[[str], Any]) -> Iterator[Connection]:
        """A nested transaction(): inside another block, or in a transaction begun with a raw `BEGIN`."""
        # isolation_level is left alone: setting it commits an open transaction on older Pythons, and sqlite3 runs
        # SAVEPOINT / RELEASE as written either way
        name = f"lyn_sp_{self._tx_depth + 1}"
        run(f"SAVEPOINT {name}")
        self._enter_level()
        try:
            yield self
        except BaseException:
            self._leave_level(keep=False)  # its writes are undone, so its callbacks never run
            tidy_up("a failed inner transaction", lambda: (run(f"ROLLBACK TO SAVEPOINT {name}"), run(f"RELEASE SAVEPOINT {name}")))
            raise
        run(f"RELEASE SAVEPOINT {name}")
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
        self._changed_tables.append(set())

    def _leave_level(self, *, keep: bool) -> list[Callable[[], Any]]:
        """Closes the innermost level and returns its callbacks; `keep` hands them to the level around it."""
        self._tx_depth -= 1
        callbacks = self._after_commit.pop() if self._after_commit else []
        if self._changed_tables:
            self._changed_tables.pop()
        if keep and self._after_commit:
            self._after_commit[-1].extend(callbacks)
            return []
        return callbacks

    def table(self, name: str) -> Query:
        return Query(self, str(name))

    def quote_ident(self, name: str) -> str:
        return _dialects.quote(name, self.dialect)

    def close(self) -> None:
        with self._lock:
            self._raw_tx_callbacks, self._at_end = [], []
            if self._conn is not None:
                self._conn.close()
                self._conn = None


class Db:
    Error = DbError
    Connection = Connection
    Query = Query
    Model = Model
    Migrator = Migrator
    Schema = Schema
    belongs_to = staticmethod(belongs_to)
    has_one = staticmethod(has_one)
    has_many = staticmethod(has_many)

    _factories: dict[str, Callable[[], Connection]] = {}
    _connections: dict[str, Connection] = {}
    _dialects: dict[str, str] = {}
    # Held while a registered connection is made: of several first requests at once, all get the same one. (Reentrant: a
    # factory may use another connection.)
    _making = threading.RLock()

    @classmethod
    def register(cls, factory: Callable[[], Connection], *, name: str = "default", dialect: str | None = None) -> None:
        """A connection that is made when it is first asked for. `dialect` ("sqlite", "postgres", "mysql"): what Studio
        says it is until then."""
        with cls._making:
            cls._factories[str(name)] = factory
            cls._connections.pop(str(name), None)
            cls._dialects.pop(str(name), None)
            if dialect is not None:
                cls._dialects[str(name)] = _dialects.dialect_name(dialect)

    @classmethod
    def connect(
        cls,
        path: str = ":memory:",
        *,
        name: str = "default",
        wal: bool = False,
        native: Any = None,
        dialect: str | None = None,
        foreign_keys: bool = False,
    ) -> Connection:
        conn = Connection(path=path, wal=wal, native=native, dialect=dialect, foreign_keys=foreign_keys)
        with cls._making:
            cls._connections[str(name)] = conn
        return conn

    @classmethod
    def connection(cls, name: str = "default") -> Connection:
        key = cls._real(name)
        found = cls._connections.get(key)
        if found is not None:
            return found
        with cls._making:
            if key in cls._connections:  # by another thread, in the meantime
                return cls._connections[key]
            if key in cls._factories:
                conn = cls._factories[key]()
                cls._connections[key] = conn
                return conn
        raise DbError(f"No Lyn Db connection registered for '{key}'")

    @classmethod
    def connection_names(cls) -> list[str]:
        return list(dict.fromkeys([*cls._connections, *cls._factories]))

    @classmethod
    def drivers(cls) -> dict[str, str | None]:
        """The dialect of each connection, as registered; None where nobody has said it. Opens none."""
        found = {name: conn.dialect for name, conn in cls._connections.items()}
        return {name: found.get(name, cls._dialects.get(name)) for name in cls.connection_names()}

    @staticmethod
    def _real(name: str) -> str:
        """The connection that a name stands for now (see as_default)."""
        stand_in = _default_is.get()
        return stand_in if stand_in is not None and str(name) == "default" else str(name)

    @classmethod
    @contextmanager
    def as_default(cls, name: str) -> Iterator[None]:
        """In this block (and this thread or task alone) the connection `name` is the default one: what names no
        connection goes there."""
        token = _default_is.set(cls._real(name))
        try:
            yield
        finally:
            _default_is.reset(token)

    @classmethod
    def has_connection(cls, name: str = "default") -> bool:
        key = cls._real(name)
        return key in cls._connections or key in cls._factories

    @classmethod
    def has_table(cls, table_name: str, *, connection: str = "default") -> bool:
        """Whether a database is connected and has this table. One that can't be reached is an error, not a "no": what asks
        may decide by it who gets in."""
        return cls.has_connection(connection) and cls.connection(connection).has_table(table_name)

    @classmethod
    def columns(cls, table_name: str, *, connection: str = "default") -> list[dict[str, Any]]:
        """The columns of a table (none without a database or without the table). As has_table(), it raises when the
        database can't be reached."""
        return cls.connection(connection).columns(table_name) if cls.has_connection(connection) else []

    @classmethod
    def run_ended_callbacks(cls) -> None:
        """Connection.run_ended_callbacks() of every open connection: live() asks for it before it looks for events."""
        for conn in list(cls._connections.values()):
            conn.run_ended_callbacks()

    @classmethod
    @contextmanager
    def nothing_left_open(cls, what: str) -> Iterator[None]:
        """At the end of the block, takes back a transaction that was begun in it and never ended (a task's, a job's).
        Left open it would hold what is written next, by others, and lose it at the end."""
        before = [conn for conn in cls._connections.values() if conn.in_transaction()]
        try:
            yield
        finally:
            for conn in list(cls._connections.values()):
                if not any(conn is c for c in before):
                    conn.end_left_open(what)

    @classmethod
    def in_transaction(cls, name: str = "default") -> bool:
        """Whether a transaction is open on the connection (see Connection.in_transaction)."""
        conn = cls._connections.get(cls._real(name))
        return conn is not None and conn.in_transaction()

    @classmethod
    def transaction(cls, *, immediate: bool = False, connection: str = "default") -> Any:
        """`with Db.transaction(): ...`: all of the block's writes, or none (see Connection.transaction)."""
        return cls.connection(connection).transaction(immediate=immediate)

    @classmethod
    def schema(cls, connection: str = "default") -> Schema:
        return Schema(cls.connection(connection))

    @classmethod
    def table(cls, table_name: str, *, connection: str = "default") -> Query:
        return cls.connection(connection).table(table_name)

    @classmethod
    def reset(cls) -> None:
        with cls._making:
            for conn in cls._connections.values():
                try:
                    conn.close()
                except Exception:
                    pass
            cls._factories = {}
            cls._connections = {}
            cls._dialects = {}
