"""Reads any table of a database for Lyn Studio, whatever it is called and holds.

The query builder leaves out of a name all but letters, digits and _, which is right for names an app writes in its
code. Studio lists tables that are there already: "order-items", ones with spaces or quotes, or in another alphabet.
Here a name is quoted as it is. And one row of bytes that aren't UTF-8 in a text column must not hide the others.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Iterator


def quote(name: str, dialect: str) -> str:
    """`name` as an SQL identifier, unchanged."""
    mark = "`" if dialect == "mysql" else '"'
    return mark + name.replace(mark, mark * 2) + mark


@contextmanager
def any_text(conn: Any) -> Iterator[None]:
    """SQLite stores any bytes as text; Python refuses the whole result when some aren't UTF-8. In this block they
    are shown with the replacement character instead."""
    with conn._lock:
        raw = conn._ensure_sqlite() if conn.native is None else None
        if raw is None:
            yield
            return
        before, raw.text_factory = raw.text_factory, lambda data: data.decode("utf-8", "replace")
        try:
            yield
        finally:
            raw.text_factory = before


# Whether a column is in the table's primary key. (In PostgreSQL's own catalog: information_schema shows it to the owner only)
_IN_KEY = {
    "mysql": "c.column_key = 'PRI'",
    "postgres": "EXISTS (SELECT 1 FROM pg_index i JOIN pg_class t ON t.oid = i.indrelid JOIN pg_namespace n ON n.oid = t.relnamespace "
    "JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = ANY(i.indkey) "
    "WHERE i.indisprimary AND n.nspname = c.table_schema AND t.relname = c.table_name AND a.attname = c.column_name)",
}


def columns(conn: Any, table: str) -> list[dict[str, Any]]:
    if conn.native is None:
        with any_text(conn):
            rows = conn.query(f"PRAGMA table_info({quote(table, conn.dialect)})")
        return [_column(r["name"], r["type"], not r["notnull"], r["dflt_value"], r["pk"]) for r in rows]
    if conn._is_server:
        schema = "current_schema()" if conn.dialect == "postgres" else "database()"
        rows = conn.query(
            "SELECT c.column_name AS name, c.data_type AS type, c.is_nullable AS can_be_null, c.column_default AS given, "
            f"{_IN_KEY[conn.dialect]} AS in_key FROM information_schema.columns c "
            f"WHERE c.table_schema = {schema} AND c.table_name = ? ORDER BY c.ordinal_position",
            (table,),
        )
        # (MariaDB writes the default of a column without one as NULL, and quotes texts)
        return [_column(r["name"], r["type"], r["can_be_null"] == "YES", None if r["given"] == "NULL" else r["given"], r["in_key"]) for r in rows]
    cur = conn.native.cursor()
    cur.execute(f"SELECT * FROM {quote(table, conn.dialect)} LIMIT 0")
    return [_column(d[0], "", d[6] is not False, None, False) for d in (cur.description or [])]


def _column(name: Any, type: Any, nullable: bool, default: Any, key: Any) -> dict[str, Any]:
    return {"name": str(name), "type": str(type), "nullable": nullable, "default": None if default is None else str(default), "pk": bool(key)}


def count(conn: Any, table: str) -> int:
    row = conn.query_one(f"SELECT COUNT(*) AS n FROM {quote(table, conn.dialect)}")
    return int((row or {}).get("n") or 0)


def rows(conn: Any, table: str, cols: list[dict[str, Any]], limit: int, offset: int) -> list[dict[str, Any]]:
    """A page of rows, the newest first when the table has an `id`."""
    key = next((c["name"] for c in cols if c["name"].lower() == "id"), None)
    order = f" ORDER BY {quote(key, conn.dialect)} DESC" if key else ""
    sql = f"SELECT * FROM {quote(table, conn.dialect)}{order} LIMIT {int(limit)} OFFSET {int(offset)}"
    with any_text(conn):
        return list(conn.query(sql))
