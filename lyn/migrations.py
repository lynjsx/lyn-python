"""Schema migrations, tracked in `_lyn_migrations`: a list of (name, SQL), or the files of database/migrations.

    # database/migrations/20261218120000_create_posts.py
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
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Callable, Iterable, Union

from ._dialects import DbError
from .schema import Schema

if TYPE_CHECKING:
    from .db import Connection

DIRECTORY = os.path.join("database", "migrations")
Step = Union[str, Callable[..., Any], None]
_DOWN_RE = re.compile(r"^--\s*down\s*$", re.IGNORECASE | re.MULTILINE)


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


class Migrator:
    def __init__(self, conn: Connection | None = None) -> None:
        if conn is None:
            from .db import Db

            conn = Db.connection()
        self._conn = conn

    def run(self, migrations: dict[str, Step] | Iterable[tuple[str, Step]]) -> list[str]:
        """Applies the migrations that aren't yet, in order, and returns their names: each is SQL, or a function given
        (schema, connection)."""
        self._ensure_table()
        applied = {r["name"] for r in self._conn.query("SELECT name FROM _lyn_migrations")}
        row = self._conn.query_one("SELECT MAX(batch) AS b FROM _lyn_migrations")
        batch = int((row or {}).get("b") or 0) + 1
        ran: list[str] = []
        for name, step in list(migrations.items()) if isinstance(migrations, dict) else migrations:
            if str(name) in applied:
                continue
            # The migration and its record together: one that fails partway leaves neither (but MySQL commits each
            # CREATE and ALTER by itself)
            with self._conn.transaction():
                self._step(step)
                self._conn.execute(
                    "INSERT INTO _lyn_migrations (name, applied_at, batch) VALUES (?, ?, ?)",
                    (str(name), datetime.now(timezone.utc).isoformat(), batch),
                )
            ran.append(str(name))
        return ran

    @staticmethod
    def files(directory: str) -> list[MigrationFile]:
        """The migrations of a folder, in file-name order."""
        out = []
        for fn in sorted(os.listdir(directory)) if os.path.isdir(directory) else []:
            name, ext = os.path.splitext(fn)
            path = os.path.join(directory, fn)
            if ext == ".sql":
                with open(path, encoding="utf-8") as fh:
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
        return self.run([(m.name, m.up) for m in self.files(directory)])

    def rollback(self, directory: str = DIRECTORY, *, steps: int = 1) -> list[str]:
        """Undoes the last batch (or the last `steps` ones) with the files' down parts; returns the names undone."""
        self._ensure_table()
        downs = {m.name: m.down for m in self.files(directory)}
        rows = self._conn.query("SELECT DISTINCT batch FROM _lyn_migrations ORDER BY batch DESC")
        undone: list[str] = []
        for batch in [int(r["batch"]) for r in rows][: max(0, int(steps))]:
            for r in self._conn.query("SELECT name FROM _lyn_migrations WHERE batch = ? ORDER BY name DESC", [batch]):
                name = r["name"]
                if not downs.get(name):
                    raise DbError(f"The migration {name} has no down part (or its file is gone): it can't be undone")
                with self._conn.transaction():
                    self._step(downs[name])
                    self._conn.execute("DELETE FROM _lyn_migrations WHERE name = ?", [name])
                undone.append(name)
        return undone

    def status(self, directory: str = DIRECTORY) -> list[dict[str, Any]]:
        """`{"name", "applied_at", "batch"}` for every file (None: not applied), then what was applied without one."""
        self._ensure_table()
        rows = {r["name"]: r for r in self._conn.query("SELECT name, applied_at, batch FROM _lyn_migrations ORDER BY name")}
        nothing = {"applied_at": None, "batch": None}
        files = [{**nothing, **rows.pop(m.name, {}), "name": m.name} for m in self.files(directory)]
        return files + list(rows.values())

    def _step(self, step: Step) -> None:
        if callable(step):
            step(Schema(self._conn), self._conn)
            return
        for sql in statements(str(step)):
            self._conn.execute(sql)

    def _ensure_table(self) -> None:
        # (VARCHAR: MySQL can't index a TEXT key)
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS _lyn_migrations (name VARCHAR(255) PRIMARY KEY, applied_at TEXT NOT NULL, "
            "batch INTEGER NOT NULL DEFAULT 1)"
        )
        if "batch" not in {c["name"] for c in self._conn.columns("_lyn_migrations")}:  # a table of an older version
            self._conn.execute("ALTER TABLE _lyn_migrations ADD COLUMN batch INTEGER NOT NULL DEFAULT 1")
