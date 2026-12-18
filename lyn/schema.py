"""The schema builder: tables written once, in Python, for SQLite, PostgreSQL and MySQL/MariaDB.

    def notes(t):
        t.id()
        t.foreign_id("user_id").constrained().cascade_on_delete()
        t.string("title", 140)
        t.boolean("done").default(False)
        t.timestamps()

    Db.schema().create("notes", notes)
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Callable

from ._dialects import DbError, id_column
from .model import plural

if TYPE_CHECKING:
    from .db import Connection

NOW: Any = object()  # the default "the time the row is written" (Column.default_now)

_TYPES: dict[str, dict[str, str]] = {
    "string": {"": "VARCHAR({})"},
    "text": {"": "TEXT"},
    "long_text": {"mysql": "LONGTEXT", "": "TEXT"},
    "integer": {"mysql": "INT", "": "INTEGER"},
    "big_integer": {"sqlite": "INTEGER", "": "BIGINT"},
    "foreign_id": {"sqlite": "INTEGER", "mysql": "BIGINT UNSIGNED", "": "BIGINT"},
    "float": {"sqlite": "REAL", "mysql": "DOUBLE", "": "DOUBLE PRECISION"},
    "decimal": {"sqlite": "NUMERIC({},{})", "": "DECIMAL({},{})"},
    "boolean": {"mysql": "TINYINT(1)", "": "BOOLEAN"},
    "date": {"": "DATE"},
    "datetime": {"postgres": "TIMESTAMP", "": "DATETIME"},
    "json": {"sqlite": "TEXT", "postgres": "JSONB", "": "JSON"},
}
_ON_DELETE = ("CASCADE", "SET NULL", "RESTRICT", "NO ACTION")


class Column:
    """One column: its type, and what is chained after it. A column is NOT NULL unless nullable()."""

    def __init__(self, conn: Connection, kind: str, name: str, args: tuple[int, ...] = ()) -> None:
        self._conn = conn
        self._kind = kind
        self.name = name
        self._args = args
        self._nullable = False
        self._default: tuple[Any, ...] = ()
        self._unique = False
        self._index = False
        self._reference: tuple[str, str] | None = None
        self._on_delete = ""

    def nullable(self, on: bool = True) -> Column:
        self._nullable = bool(on)
        return self

    def default(self, value: Any) -> Column:
        self._default = (value,)
        return self

    def default_now(self) -> Column:
        """The time the row is written, set by the database."""
        return self.default(NOW)

    def unique(self) -> Column:
        self._unique = True
        return self

    def index(self) -> Column:
        self._index = True
        return self

    def references(self, table: str, column: str = "id") -> Column:
        self._reference = (str(table), str(column))
        return self

    def constrained(self, table: str | None = None, column: str = "id") -> Column:
        """foreign_id("user_id").constrained() references users (id), the table named from the column."""
        return self.references(table or plural(self.name.removesuffix("_id")), column)

    def on_delete(self, what: str) -> Column:
        action = str(what).upper().replace("_", " ")
        if action not in _ON_DELETE:
            raise DbError(f"on_delete() takes {', '.join(_ON_DELETE)}, not {what!r}")
        self._on_delete = action
        return self

    def cascade_on_delete(self) -> Column:
        return self.on_delete("CASCADE")

    def null_on_delete(self) -> Column:
        return self.on_delete("SET NULL")

    def to_sql(self, *, unique: bool = True) -> str:
        name = self._conn.quote_ident(self.name)
        if self._kind == "id":
            return f"{name} {id_column(self._conn.dialect)}"
        types = _TYPES[self._kind]
        sql = f"{name} {types.get(self._conn.dialect, types['']).format(*self._args)}"
        sql += " NULL" if self._nullable else " NOT NULL"
        if self._default:
            sql += f" DEFAULT {self._literal(self._default[0])}"
        return sql + (" UNIQUE" if self._unique and unique else "")

    def references_sql(self) -> str:
        if self._reference is None:
            return ""
        q = self._conn.quote_ident
        sql = f"REFERENCES {q(self._reference[0])} ({q(self._reference[1])})"
        return f"{sql} ON DELETE {self._on_delete}" if self._on_delete else sql

    def _literal(self, value: Any) -> str:
        dialect = self._conn.dialect
        if value is NOW:
            return "CURRENT_TIMESTAMP"
        if value is None:
            return "NULL"
        if isinstance(value, bool):
            return str(value).upper() if dialect == "postgres" else str(int(value))
        if isinstance(value, (int, float)):
            return repr(value)
        text = str(value)
        if "\x00" in text:
            raise DbError("A default can't hold a NUL byte")
        if dialect == "mysql":
            text = text.replace("\\", "\\\\")
        quoted = "'" + text.replace("'", "''") + "'"
        # (MySQL takes a default for TEXT and JSON only as an expression)
        return f"({quoted})" if dialect == "mysql" and self._kind in ("text", "long_text", "json") else quoted


class Blueprint:
    """What the function given to Schema.create() / Schema.table() describes."""

    def __init__(self, conn: Connection, table: str, *, altering: bool = False) -> None:
        self._conn = conn
        self._table = str(table)
        self._altering = altering
        self.columns: list[Column] = []
        self.dropped: list[str] = []
        self._indexes: list[tuple[list[str], bool]] = []

    def _add(self, kind: str, name: str, *args: int) -> Column:
        col = Column(self._conn, kind, str(name), args)
        self.columns.append(col)
        return col

    def id(self, name: str = "id") -> Column:
        """The primary key: a number the database makes."""
        return self._add("id", name)

    def string(self, name: str, length: int = 255) -> Column:
        return self._add("string", name, int(length))

    def text(self, name: str) -> Column:
        return self._add("text", name)

    def long_text(self, name: str) -> Column:
        """Text of any length (MySQL's TEXT ends at 64 KB)."""
        return self._add("long_text", name)

    def integer(self, name: str) -> Column:
        return self._add("integer", name)

    def big_integer(self, name: str) -> Column:
        return self._add("big_integer", name)

    def float(self, name: str) -> Column:
        return self._add("float", name)

    def decimal(self, name: str, precision: int = 10, scale: int = 2) -> Column:
        return self._add("decimal", name, int(precision), int(scale))

    def boolean(self, name: str) -> Column:
        return self._add("boolean", name)

    def date(self, name: str) -> Column:
        return self._add("date", name)

    def datetime(self, name: str) -> Column:
        return self._add("datetime", name)

    def json(self, name: str) -> Column:
        return self._add("json", name)

    def foreign_id(self, name: str) -> Column:
        """The id of a row of another table: `t.foreign_id("user_id").constrained().cascade_on_delete()`."""
        return self._add("foreign_id", name)

    def timestamps(self) -> None:
        """created_at, which the database sets when a row doesn't, and updated_at."""
        created = self.datetime("created_at")
        # (SQLite can't add a column whose default is the current time to a table that exists)
        created.nullable() if self._altering and self._conn.dialect == "sqlite" else created.default_now()
        self.datetime("updated_at").nullable()

    def soft_deletes(self, name: str = "deleted_at") -> Column:
        return self.datetime(name).nullable()

    def index(self, *cols: str) -> None:
        self._indexes.append((list(cols), False))

    def unique(self, *cols: str) -> None:
        """At most one row with these columns' values together."""
        self._indexes.append((list(cols), True))

    def drop_column(self, *names: str) -> None:
        self.dropped.extend(names)

    def index_statements(self) -> list[str]:
        q = self._conn.quote_ident
        out = []
        for cols, uniq in [*self._indexes, *(([c.name], False) for c in self.columns if c._index)]:
            name = q(f"{self._table}_{'_'.join(cols)}_{'unique' if uniq else 'index'}")
            out.append(
                f"CREATE {'UNIQUE ' if uniq else ''}INDEX {name} ON {q(self._table)} ({', '.join(map(q, cols))})"
            )
        return out


class Schema:
    def __init__(self, conn: Connection | None = None) -> None:
        if conn is None:
            from .db import Db

            conn = Db.connection()
        self.db = conn

    def create(self, table: str, define: Callable[[Blueprint], Any]) -> None:
        t = Blueprint(self.db, table)
        define(t)
        q = self.db.quote_ident
        parts = [c.to_sql() for c in t.columns]
        parts += [f"FOREIGN KEY ({q(c.name)}) {c.references_sql()}" for c in t.columns if c._reference]
        self.db.execute(f"CREATE TABLE {q(table)} (\n  " + ",\n  ".join(parts) + "\n)")
        for sql in t.index_statements():
            self.db.execute(sql)

    def create_missing(self, table: str, define: Callable[[Blueprint], Any]) -> None:
        """create(), unless the table is there already: also when another process makes it at the same moment."""
        if self.has_table(table):
            return
        try:
            self.create(table, define)
        except Exception:
            if not self.has_table(table):
                raise

    def table(self, table: str, define: Callable[[Blueprint], Any]) -> None:
        """Adds and drops columns and indexes of a table that exists."""
        t = Blueprint(self.db, table, altering=True)
        define(t)
        name = self.db.quote_ident(table)
        for c in t.columns:
            if c._unique:  # (SQLite can't add a UNIQUE column: a unique index does the same)
                t.unique(c.name)
            self.db.execute(f"ALTER TABLE {name} ADD COLUMN {c.to_sql(unique=False)} {c.references_sql()}".rstrip())
        for sql in t.index_statements():
            self.db.execute(sql)
        for col in t.dropped:
            self.db.execute(f"ALTER TABLE {name} DROP COLUMN {self.db.quote_ident(col)}")

    def drop(self, table: str) -> None:
        self.db.execute(f"DROP TABLE {self.db.quote_ident(table)}")

    def drop_if_exists(self, table: str) -> None:
        self.db.execute(f"DROP TABLE IF EXISTS {self.db.quote_ident(table)}")

    def rename(self, old: str, new: str) -> None:
        self.db.execute(f"ALTER TABLE {self.db.quote_ident(old)} RENAME TO {self.db.quote_ident(new)}")

    def has_table(self, table: str) -> bool:
        return self.db.has_table(table)

    def has_column(self, table: str, column: str) -> bool:
        return str(column) in {c["name"] for c in self.db.columns(table)}
