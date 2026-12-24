"""Schema migrations, tracked in `_lyn_migrations`: a list of (name, SQL), or the files of database/migrations.

    # database/migrations/2026_12_18_120000_create_posts.py
    def up(schema, db):
        schema.create("posts", lambda t: (t.id(), t.string("title"), t.timestamps()))

    def down(schema, db):
        schema.drop("posts")

A `.sql` file works too: what follows a line `-- down` undoes it.
"""

from __future__ import annotations

import importlib.util
import os
import re
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Callable, Iterable, Iterator, Union

from ._dialects import DbError, tidy_up
from .schema import Schema

if TYPE_CHECKING:
    from .db import Connection

DIRECTORY = os.path.join("database", "migrations")
Step = Union[str, Callable[..., Any], None]
_DOWN_RE = re.compile(r"^--\s*down\s*$", re.IGNORECASE | re.MULTILINE)
# The advisory lock on PostgreSQL that one migrator holds while it works ("lyn" and a number)
_PG_LOCK = 0x6C796E01
_BUSY = "Another migration of this database is still running"


# The time that the name of a new migration begins with (older versions wrote it without the _)
_STAMP = "%Y_%m_%d_%H%M%S"
_STAMP_RE = re.compile(r"(?:\d{4}_\d\d_\d\d_\d{6}|\d{14})(?=_)", re.ASCII)


def new_stamp(directory: str, now: datetime | None = None) -> str:
    """What a new file's name in `directory` begins with: the time, in UTC. Migrations run in the order of their names, so
    it is always later than that of the newest one there: of two in the same second, the later one gets the next."""
    stamp = (now or datetime.now(timezone.utc)).strftime(_STAMP)
    names = os.listdir(directory) if os.path.isdir(directory) else []
    newest = max((m.group(0) for m in map(_STAMP_RE.match, names) if m), default="")
    return stamp if newest < stamp else next_stamp(newest)


def next_stamp(stamp: str) -> str:
    """The stamp of a second later."""
    digits = stamp.replace("_", "")
    try:
        return (datetime.strptime(digits, "%Y%m%d%H%M%S") + timedelta(seconds=1)).strftime(_STAMP)
    except (ValueError, OverflowError):  # (no time: 2026_99_99_000000)
        return f"{int(digits or 0) + 1:014d}"


@dataclass
class MigrationFile:
    name: str
    up: Step
    down: Step


def statements(sql: str) -> list[str]:
    """The statements of an SQL text: split at each `;` that isn't in a string, a comment or a BEGIN ... END body."""
    out: list[str] = []
    cur = ""
    depth = 0
    for m in re.finditer(r"""'(?:[^']|'')*'|"[^"]*"|`[^`]*`|--[^\n]*|/\*.*?\*/|(\$\w*\$).*?\1|\w+|;|.""", sql, re.DOTALL):
        text = m.group(0)
        word = text.upper()
        if re.match(r"\s*CREATE\s+(TEMP\s+|TEMPORARY\s+)?TRIGGER\b", cur, re.IGNORECASE):
            depth += 1 if word in ("BEGIN", "CASE") else -1 if word == "END" else 0
        if text == ";" and depth <= 0:
            out.append(cur)
            cur, depth = "", 0
        elif not text.startswith("--"):
            cur += text
    return [s.strip() for s in [*out, cur] if s.strip()]


def _name_it(exc: Exception, name: str) -> None:
    """Puts the migration's name in front of the error's message (the driver's own says only what was wrong)."""
    told = f"Migration {name}: "
    # (pymysql: a number and the text; most others: the text)
    at = next((i for i, part in enumerate(exc.args[:2]) if isinstance(part, str)), None)
    if at is not None and not exc.args[at].startswith("Migration "):
        exc.args = (*exc.args[:at], told + exc.args[at], *exc.args[at + 1 :])


class Migrator:
    # Seconds to wait for another process that migrates the same database
    LOCK_WAIT = 60
    # While a command such as `lynpy migrate:status` runs the app's bootstrap file, what that file would migrate waits: the
    # command says what ran, or runs it itself. "folder": what run_dir() would run, "all": run() too
    _held = ""

    @classmethod
    @contextmanager
    def hold(cls, what: str) -> Iterator[None]:
        """An app migrates in its bootstrap file when it is served, not in a command."""
        before, Migrator._held = Migrator._held, what
        try:
            yield
        finally:
            Migrator._held = before

    def __init__(self, conn: Connection | None = None) -> None:
        if conn is None:
            from .db import Db

            conn = Db.connection()
        self._conn = conn

    def run(self, migrations: dict[str, Step] | Iterable[tuple[str, Step]]) -> list[str]:
        """Applies the migrations that aren't yet, in order, and returns their names: each is SQL, or a function given
        (schema, connection). Started twice at once (two clicks, or the command and Studio), each migration still runs
        once."""
        ran: list[str] = []
        if Migrator._held == "all":
            return ran
        with self._alone():
            self._ensure_table()
            applied = {r["name"] for r in self._conn.query("SELECT name FROM _lyn_migrations")}
            row = self._conn.query_one("SELECT MAX(batch) AS b FROM _lyn_migrations")
            batch = int((row or {}).get("b") or 0) + 1
            for name, step in list(migrations.items()) if isinstance(migrations, dict) else migrations:
                if str(name) in applied:
                    continue
                # The migration and its record together: one that fails partway leaves neither (but MySQL commits each
                # CREATE and ALTER by itself)
                with self._conn.transaction(immediate=True):
                    if self._applied(str(name)):
                        continue  # by another process, since the list above was read
                    self._step(step, str(name))
                    self._conn.execute(
                        "INSERT INTO _lyn_migrations (name, applied_at, batch) VALUES (?, ?, ?)",
                        (str(name), datetime.now(timezone.utc).isoformat(), batch),
                    )
                ran.append(str(name))
        return ran

    @contextmanager
    def _alone(self) -> Iterator[None]:
        """One migrator at a time: this connection's lock for the threads of this process, and between processes the
        server's own lock (SQLite: each migration's transaction takes the write lock before it looks)."""
        conn = self._conn
        with conn._lock:
            if not conn._is_server:
                yield
            elif conn.dialect == "postgres":
                until = time.monotonic() + self.LOCK_WAIT
                while not (conn.query_one("SELECT pg_try_advisory_lock(?) AS got", [_PG_LOCK]) or {}).get("got"):
                    if time.monotonic() >= until:
                        raise DbError(_BUSY)
                    time.sleep(0.1)
                try:
                    yield
                finally:
                    tidy_up("a migration", lambda: conn.query("SELECT pg_advisory_unlock(?)", [_PG_LOCK]))
            else:
                lock = "LEFT(CONCAT('lyn_migrations.', DATABASE()), 64)"
                if not (conn.query_one(f"SELECT GET_LOCK({lock}, {int(self.LOCK_WAIT)}) AS got") or {}).get("got"):
                    raise DbError(_BUSY)
                try:
                    yield
                finally:
                    tidy_up("a migration", lambda: conn.query(f"SELECT RELEASE_LOCK({lock}) AS freed"))

    def _applied(self, name: str) -> bool:
        return self._conn.query_one("SELECT 1 AS ok FROM _lyn_migrations WHERE name = ?", [name]) is not None

    @staticmethod
    def files(directory: str) -> list[MigrationFile]:
        """The migrations of a folder, in file-name order."""
        out = []
        for fn in sorted(os.listdir(directory)) if os.path.isdir(directory) else []:
            name, ext = os.path.splitext(fn)
            path = os.path.join(directory, fn)
            if ext == ".sql":
                with open(path, encoding="utf-8-sig") as fh:
                    up, _, down = (_DOWN_RE.sub("\x00", fh.read(), count=1)).partition("\x00")
                out.append(MigrationFile(name, up.strip(), down.strip() or None))
            elif ext == ".py" and not name.startswith(("_", ".")):
                spec = importlib.util.spec_from_file_location(f"lyn_migration_{re.sub(r'[^0-9A-Za-z]', '_', name)}", path)
                assert spec is not None and spec.loader is not None
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                if not callable(getattr(mod, "up", None)):
                    raise DbError(f"{path} needs a function: def up(schema, db):")
                out.append(MigrationFile(name, mod.up, getattr(mod, "down", None)))
        return out

    def run_dir(self, directory: str = DIRECTORY) -> list[str]:
        return [] if Migrator._held else self.run([(m.name, m.up) for m in self.files(directory)])

    def rollback(self, directory: str = DIRECTORY, *, steps: int = 1) -> list[str]:
        """Undoes the last batch (or the last `steps` ones) with the files' down parts; returns the names undone."""
        downs = {m.name: m.down for m in self.files(directory)}
        undone: list[str] = []
        with self._alone():
            self._ensure_table()
            rows = self._conn.query("SELECT DISTINCT batch FROM _lyn_migrations ORDER BY batch DESC")
            for batch in [int(r["batch"]) for r in rows][: max(0, int(steps))]:
                for r in self._conn.query("SELECT name FROM _lyn_migrations WHERE batch = ? ORDER BY name DESC", [batch]):
                    name = r["name"]
                    if not downs.get(name):
                        raise DbError(f"The migration {name} has no down part (or its file is gone): it can't be undone")
                    with self._conn.transaction(immediate=True):
                        if not self._applied(name):
                            continue  # another process undid it meanwhile
                        self._step(downs[name], name)
                        self._conn.execute("DELETE FROM _lyn_migrations WHERE name = ?", [name])
                    undone.append(name)
        return undone

    def status(self, directory: str = DIRECTORY) -> list[dict[str, Any]]:
        """`{"name", "applied_at", "batch"}` for every file (None: not applied), then what was applied without one. It
        only reads: a database that was never migrated gets no table for it."""
        found = self._conn.query("SELECT * FROM _lyn_migrations ORDER BY name") if self._conn.has_table("_lyn_migrations") else []
        rows = {r["name"]: {"name": r["name"], "applied_at": r["applied_at"], "batch": r.get("batch", 1)} for r in found}
        nothing = {"applied_at": None, "batch": None}
        files = [{**nothing, **rows.pop(m.name, {}), "name": m.name} for m in self.files(directory)]
        return files + list(rows.values())

    def _step(self, step: Step, name: str) -> None:
        try:
            if callable(step):
                step(Schema(self._conn), self._conn)
                return
            for sql in statements(str(step)):
                self._conn.execute(sql)
        except Exception as exc:
            _name_it(exc, name)
            raise

    def _ensure_table(self) -> None:
        if not self._conn.has_table("_lyn_migrations"):  # (VARCHAR: MySQL can't index a TEXT key)
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS _lyn_migrations (name VARCHAR(255) PRIMARY KEY, applied_at TEXT NOT NULL, "
                "batch INTEGER NOT NULL DEFAULT 1)"
            )
        if "batch" not in {c["name"] for c in self._conn.columns("_lyn_migrations")}:  # a table of an older version
            self._conn.execute("ALTER TABLE _lyn_migrations ADD COLUMN batch INTEGER NOT NULL DEFAULT 1")
