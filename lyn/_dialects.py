"""How SQLite, PostgreSQL and MySQL/MariaDB differ, for a DB-API connection given with `native=`: placeholders,
quoting, the new row's id, what tables there are. The rest of `lyn.db` writes `?` and calls these.
"""

from __future__ import annotations

import logging
import re
import sys
from functools import lru_cache
from typing import Any, Callable

log = logging.getLogger("lyn.db")

IDENT_RE = re.compile(r"[^A-Za-z0-9_]")

# Driver package (the first part of the connection class's module) -> dialect
_DRIVERS = {
    "sqlite3": "sqlite",
    "pysqlite3": "sqlite",
    "psycopg": "postgres",
    "psycopg2": "postgres",
    "pg8000": "postgres",
    "pymysql": "mysql",
    "MySQLdb": "mysql",
    "mysql": "mysql",
    "mariadb": "mysql",
}
_ALIASES = {
    "sqlite": "sqlite",
    "postgres": "postgres",
    "postgresql": "postgres",
    "pgsql": "postgres",
    "mysql": "mysql",
    "mariadb": "mysql",
}


class DbError(Exception):
    """Raised on database configuration or execution errors."""


def tidy_up(what: str, undo: Callable[[], Any]) -> None:
    """Runs what puts a connection right after an error: a ROLLBACK, giving back a lock. When that fails too (mostly the
    connection is gone) it is only logged, so that the first error is the one that is told."""
    try:
        undo()
    except Exception as exc:
        log.warning("after %s, the connection couldn't be put right: %s: %s", what, type(exc).__name__, exc)


def dialect_name(name: str) -> str:
    found = _ALIASES.get(str(name).lower())
    if found is None:
        raise DbError(f"Unknown dialect {name!r}: use sqlite, postgres or mysql")
    return found


def detect(native: Any) -> tuple[str, str]:
    """(dialect, paramstyle) of a DB-API connection. An unknown driver (a wrapper, say) is taken for SQLite's:
    pass dialect= to Db.connect when it isn't."""
    for cls in type(native).__mro__:
        root = str(getattr(cls, "__module__", "")).split(".")[0]
        if root in _DRIVERS:
            return _DRIVERS[root], _paramstyle(root)
    return "sqlite", "qmark"


def _paramstyle(root: str) -> str:
    for name in (root, "pg8000.dbapi" if root == "pg8000" else "mysql.connector"):
        style = getattr(sys.modules.get(name), "paramstyle", None)
        if isinstance(style, str):
            return style
    return "qmark" if _DRIVERS[root] == "sqlite" else "format"


# Text a placeholder can't be in: strings (E'..\'..' is MySQL's and Postgres's own), quoted names, comments, $tag$..$tag$
_SKIP_RE = re.compile(
    r"""'(?:[^'\\]|''|\\.)*'|"(?:[^"]|"")*"|`(?:[^`]|``)*`|--[^\n]*|/\*.*?\*/|(\$[A-Za-z_0-9]*\$).*?\1|\?\?|\?|%s|%""",
    re.DOTALL,
)
_PG_SKIP_RE = re.compile(_SKIP_RE.pattern.replace(r"'(?:[^'\\]|''|\\.)*'", r"\b[eE]'(?:[^'\\]|''|\\.)*'|'(?:[^']|'')*'"), re.DOTALL)


@lru_cache(maxsize=2000)
def placeholders(sql: str, dialect: str, style: str) -> str:
    """`sql` with its `?` as the driver wants them. `??` is a question mark (Postgres's JSON operator), and SQL that has
    the driver's own `%s` and no `?` is left as it is. Style "none": SQL without values, which the driver doesn't format."""
    if style == "qmark":
        return sql
    pattern = _PG_SKIP_RE if dialect == "postgres" else _SKIP_RE
    found = [m.group(0) for m in pattern.finditer(sql)]
    if style == "none":
        return pattern.sub(lambda m: "?" if m.group(0) == "??" else m.group(0), sql)
    if "?" not in found and "%s" in found:
        return sql
    count = 0

    def swap(m: re.Match[str]) -> str:
        nonlocal count
        text = m.group(0)
        if text == "?":
            count += 1
            return f":{count}" if style == "numeric" else "%s"
        if text == "??":
            return "?"
        # The driver formats the whole text, so a % in it (LIKE 'a%') has to be doubled
        return text if style == "numeric" else text.replace("%", "%%")

    return pattern.sub(swap, sql)


def quote(name: str, dialect: str) -> str:
    mark = "`" if dialect == "mysql" else '"'
    return f"{mark}{IDENT_RE.sub('', str(name))}{mark}"


def id_column(dialect: str) -> str:
    """The type of an `id` column that numbers its rows."""
    return {
        "postgres": "BIGSERIAL PRIMARY KEY",
        "mysql": "BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY",
    }.get(dialect, "INTEGER PRIMARY KEY AUTOINCREMENT")
