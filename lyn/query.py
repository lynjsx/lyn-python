"""The query builder: `Db.table("posts").where("status", "published").order_by("id", "desc").get()`.

Values are always bound; names are letters, digits and _ only, with a table before a dot ("posts.title").
"""

from __future__ import annotations

import copy
import re
from typing import TYPE_CHECKING, Any, Callable, Iterable

from ._dialects import IDENT_RE, DbError
from .runtime.live_hub import LiveHub

if TYPE_CHECKING:
    from .db import Connection

MISSING: Any = object()
_OPERATORS = frozenset({"=", "!=", "<>", "<", "<=", ">", ">=", "LIKE", "NOT LIKE", "IN", "NOT IN"})
_COMPARISONS = frozenset({"=", "!=", "<>", "<", "<=", ">", ">="})
_AGGREGATE_RE = re.compile(r"\s*(COUNT|SUM|AVG|MIN|MAX)\s*\(\s*(DISTINCT\s+)?(\*|[\w.]+)\s*\)\s*", re.IGNORECASE)
_AS_RE = re.compile(r"\s+AS\s+", re.IGNORECASE)


def _flat(values: Iterable[Any]) -> list[str]:
    out: list[str] = []
    for v in values:
        if isinstance(v, (list, tuple)):
            out.extend(str(x) for x in v)
        else:
            out.append(str(v))
    return out


class Query:
    def __init__(self, conn: Connection, table: str, *, model: Any = None) -> None:
        self._conn = conn
        self._table = table
        # The Model class whose rows these are: its relations (with_), hidden columns, casts and soft deletes
        self._model = model
        self._cols: list[str] = ["*"]
        self._distinct = False
        self._joins: list[str] = []
        self._wheres: list[tuple[str, str]] = []  # [("AND" | "OR", sql)]
        self._params: list[Any] = []
        self._groups: list[str] = []
        self._havings: list[str] = []
        self._having_params: list[Any] = []
        self._orders: list[str] = []
        self._limit_val: int | None = None
        self._offset_val: int | None = None
        self._lock = False
        self._eager: list[str] = []
        self._trashed = "without"
        self._hidden: list[str] = []
        self._notify = True

    def _clone(self) -> Query:
        new = copy.copy(self)
        for name, value in vars(self).items():
            if isinstance(value, list):
                setattr(new, name, list(value))
        return new

    # --- what to read ---

    def select(self, *cols: str | list[str] | tuple[str, ...]) -> Query:
        """Columns: "title", "posts.title", "posts.*", "users.name AS author", "COUNT(*) AS n", "SUM(total) AS total"."""
        self._cols = _flat(cols) or self._cols
        return self

    def distinct(self) -> Query:
        self._distinct = True
        return self

    def where(self, col: Any, op_or_val: Any = MISSING, val: Any = MISSING) -> Query:
        """`where("status", "draft")`, `where("views", ">", 10)`, `where({"status": "draft", "author": "ada"})`, or a
        group in parentheses: `where(lambda q: q.where("a", 1).or_where("b", 2))`. None is NULL."""
        return self._add_where("AND", col, op_or_val, val)

    def or_where(self, col: Any, op_or_val: Any = MISSING, val: Any = MISSING) -> Query:
        """The forms where() takes, joined to what is before it with OR."""
        return self._add_where("OR", col, op_or_val, val)

    def where_in(self, col: str, values: Iterable[Any]) -> Query:
        return self.where(col, "IN", list(values))

    def where_not_in(self, col: str, values: Iterable[Any]) -> Query:
        return self.where(col, "NOT IN", list(values))

    def where_null(self, col: str) -> Query:
        return self._push_where("AND", f"{self._ident(col)} IS NULL")

    def where_not_null(self, col: str) -> Query:
        return self._push_where("AND", f"{self._ident(col)} IS NOT NULL")

    def join(self, table: str, left: str, op: str, right: str) -> Query:
        """`join("users", "users.id", "=", "posts.user_id")`"""
        return self._join("INNER", table, left, op, right)

    def left_join(self, table: str, left: str, op: str, right: str) -> Query:
        return self._join("LEFT", table, left, op, right)

    def group_by(self, *cols: str | list[str] | tuple[str, ...]) -> Query:
        self._groups.extend(self._ident(c) for c in _flat(cols))
        return self

    def having(self, expr: str, op: str, val: Any) -> Query:
        """`having("COUNT(*)", ">", 2)`: what each group must have."""
        self._havings.append(f"{self._expression(expr)} {self._comparison(op)} ?")
        self._having_params.append(val)
        return self

    def order_by(self, col: str, direction: str = "asc") -> Query:
        d = "DESC" if str(direction).upper() == "DESC" else "ASC"
        self._orders.append(f"{self._expression(col)} {d}")
        return self

    def limit(self, n: int) -> Query:
        self._limit_val = int(n)
        return self

    def offset(self, n: int) -> Query:
        self._offset_val = int(n)
        return self

    def lock_for_update(self) -> Query:
        """Keeps the rows it reads from changing until the surrounding transaction ends (SELECT ... FOR UPDATE).
        SQLite has one write lock: take it with `transaction(immediate=True)`."""
        if not self._conn.in_transaction():
            raise DbError("lock_for_update() holds only inside `with Db.connection().transaction():`")
        self._lock = self._conn.dialect != "sqlite"
        return self

    def hide(self, *cols: str | list[str] | tuple[str, ...]) -> Query:
        """Leaves these columns out of the rows get() and first() return (a model's query hides its `hidden` ones)."""
        self._hidden = [IDENT_RE.sub("", c).lower() for c in _flat(cols)]
        return self

    def with_(self, *relations: str | list[str] | tuple[str, ...]) -> Query:
        """A model's query also loads these relations, with one query each: `Post.with_("user", "comments.author")`."""
        if self._model is None:
            raise DbError("with_() needs a model's query (Post.with_('user')), not a table's")
        self._eager.extend(_flat(relations))
        return self

    def with_trashed(self) -> Query:
        """For a model with soft_deletes: its deleted rows too."""
        self._trashed = "with"
        return self

    def only_trashed(self) -> Query:
        self._trashed = "only"
        return self

    # --- reading ---

    def get(self) -> list[dict[str, Any]]:
        self._record_read()
        rows = self._conn.query(self._build_select_sql(), self._all_params())
        if self._model is not None:
            rows = [self._model._cast_row(r) for r in rows]
            if self._eager and rows:
                self._model.load_relations(rows, self._eager)
        hide = self._hidden_names()
        return [{k: v for k, v in r.items() if k.lower() not in hide} for r in rows] if hide else rows

    def first(self) -> dict[str, Any] | None:
        rows = self._clone().limit(1).get()
        return rows[0] if rows else None

    def pluck(self, col: str, key: str | None = None) -> Any:
        """The values of one column; with `key`, a dict of that column to the value."""
        for name in filter(None, (col, key)):
            if IDENT_RE.sub("", name.split(".")[-1]).lower() in self._hidden:
                raise DbError(f"{name} is a hidden column of {self._table}")
        q = self._clone().select(f"{col} AS lyn_value", *([f"{key} AS lyn_key"] if key else []))
        q._eager = []
        rows = q.get()
        return {r["lyn_key"]: r["lyn_value"] for r in rows} if key else [r["lyn_value"] for r in rows]

    def value(self, col: str) -> Any:
        """One column of the first row, or None."""
        found = self._clone().limit(1).pluck(col)
        return found[0] if found else None

    def count(self) -> int:
        """How many rows match (limit and offset don't count); with group_by, how many groups."""
        self._record_read()
        if self._groups or self._distinct:
            distinct = "DISTINCT " if self._distinct else ""
            cols = self._select_list() if self._distinct or self._havings else "1 AS x"
            sql = f"SELECT COUNT(*) AS cnt FROM (SELECT {distinct}{cols}{self._from_sql()}) lyn_rows"
        else:
            sql = f"SELECT COUNT(*) AS cnt{self._from_sql()}"
        row = self._conn.query_one(sql, self._all_params())
        return int(row["cnt"]) if row else 0

    def exists(self) -> bool:
        return self.count() > 0

    def sum(self, col: str) -> Any:
        return self._aggregate("SUM", col) or 0

    def avg(self, col: str) -> Any:
        return self._aggregate("AVG", col)

    def min(self, col: str) -> Any:
        return self._aggregate("MIN", col)

    def max(self, col: str) -> Any:
        return self._aggregate("MAX", col)

    def paginate(self, page: int = 1, per_page: int = 20) -> dict[str, Any]:
        """`{"rows", "page", "per_page", "total", "pages"}`; a page below 1 is the first one."""
        size = max(1, int(per_page))
        number = max(1, int(page))
        total = self.count()
        rows = self._clone().limit(size).offset((number - 1) * size).get()
        return {"rows": rows, "page": number, "per_page": size, "total": total, "pages": max(1, -(-total // size))}

    # --- writing ---

    def insert(self, attrs: dict[str, Any]) -> Any:
        """Adds a row and returns its id: the one given, else the number the database made (0 when it made none)."""
        table = self._conn.quote_ident(self._table)
        if attrs:
            cols = ", ".join(self._conn.quote_ident(k) for k in attrs)
            sql = f"INSERT INTO {table} ({cols}) VALUES ({', '.join('?' for _ in attrs)})"
        else:
            sql = f"INSERT INTO {table} " + ("() VALUES ()" if self._conn.dialect == "mysql" else "DEFAULT VALUES")
        new_id = self._conn.insert(sql, list(attrs.values()))
        self._changed()
        given = attrs.get("id")
        return new_id if given is None else given

    def insert_many(self, rows: Iterable[dict[str, Any]]) -> int:
        """Adds several rows with the same columns in one statement; returns how many."""
        sql, params, count = self._insert_rows(rows, "insert_many")
        if count:
            self._conn.execute_rowcount(sql, params)
            self._changed()
        return count

    def upsert(self, rows: Any, unique_by: str | Iterable[str], update: Iterable[str] | None = None) -> int:
        """Adds a row (or several), or updates the one with the same `unique_by` columns, in one statement. The table
        needs a unique index on them. `update`: the columns to change (default: all the others)."""
        items = [rows] if isinstance(rows, dict) else list(rows)
        sql, params, count = self._insert_rows(items, "upsert")
        if not count:
            return 0
        row = items[0]
        unique = [unique_by] if isinstance(unique_by, str) else [str(c) for c in unique_by]
        if not unique or not set(unique) <= {str(k) for k in row}:
            raise DbError("upsert() needs the unique_by columns in every row")
        changed = [k for k in map(str, row) if k not in unique] if update is None else [str(c) for c in update]
        q = self._conn.quote_ident
        if self._conn.dialect == "mysql":
            sets = [f"{q(c)} = VALUES({q(c)})" for c in changed] or [f"{q(unique[0])} = {q(unique[0])}"]
            sql += f" ON DUPLICATE KEY UPDATE {', '.join(sets)}"
        else:
            sets = [f"{q(c)} = excluded.{q(c)}" for c in changed]
            action = f"DO UPDATE SET {', '.join(sets)}" if sets else "DO NOTHING"
            sql += f" ON CONFLICT ({', '.join(q(c) for c in unique)}) {action}"
        self._conn.execute_rowcount(sql, params)
        self._changed()
        return count

    def update(self, attrs: dict[str, Any]) -> int:
        """Changes the matching rows; returns how many."""
        sets = [f"{self._conn.quote_ident(k)} = ?" for k in attrs]
        return self._update(sets, list(attrs.values()))

    def increment(self, col: str, by: int | float = 1, attrs: dict[str, Any] | None = None) -> int:
        """Adds `by` to a column in the database itself, so two at once both count; `attrs` are set along with it."""
        name = self._conn.quote_ident(col)
        more = attrs or {}
        sets = [f"{name} = {name} + ?", *(f"{self._conn.quote_ident(k)} = ?" for k in more)]
        return self._update(sets, [by, *more.values()])

    def decrement(self, col: str, by: int | float = 1, attrs: dict[str, Any] | None = None) -> int:
        return self.increment(col, -by, attrs)

    def delete(self) -> int:
        self._only_wheres("delete")
        sql = f"DELETE FROM {self._conn.quote_ident(self._table)}{self._where_sql()}"
        return self._changed(self._conn.execute_rowcount(sql, self._params))

    def to_sql(self) -> tuple[str, list[Any]]:
        """(sql, params) of the SELECT, to look at."""
        return self._build_select_sql(), self._all_params()

    # --- internals ---

    def _record_read(self) -> None:
        if not self._table.startswith("_lyn_"):  # the framework's own tables aren't what a page shows
            LiveHub.record_read(self._table)

    def _changed(self, rows: int = 1) -> int:
        if rows and self._notify:
            channel = getattr(self._model, "live_channel", None)
            for name in dict.fromkeys(filter(None, (self._table, channel))):
                self._conn.table_changed(name)
        return rows

    def _update(self, sets: list[str], values: list[Any]) -> int:
        self._only_wheres("update")
        if not sets:
            return 0
        sql = f"UPDATE {self._conn.quote_ident(self._table)} SET {', '.join(sets)}{self._where_sql()}"
        return self._changed(self._conn.execute_rowcount(sql, values + self._params))

    def _insert_rows(self, rows: Iterable[dict[str, Any]], what: str) -> tuple[str, list[Any], int]:
        items = list(rows)
        if not items:
            return "", [], 0
        keys = list(items[0])
        if any(set(r) != set(keys) for r in items):
            raise DbError(f"{what}() needs the same columns in every row")
        one = f"({', '.join('?' for _ in keys)})"
        cols = ", ".join(self._conn.quote_ident(k) for k in keys)
        sql = f"INSERT INTO {self._conn.quote_ident(self._table)} ({cols}) VALUES {', '.join(one for _ in items)}"
        return sql, [r[k] for r in items for k in keys], len(items)

    def _push_where(self, conj: str, sql: str, *values: Any) -> Query:
        self._wheres.append((conj, sql))
        self._params.extend(values)
        return self

    def _add_where(self, conj: str, col: Any, op_or_val: Any, val: Any) -> Query:
        if callable(col) and op_or_val is MISSING:
            group = Query(self._conn, self._table)
            col(group)
            sql = group._conditions()
            return self._push_where(conj, f"({sql})", *group._params) if sql else self
        if isinstance(col, dict) and op_or_val is MISSING:
            return self._add_where(conj, lambda q: [self._equals(q, k, v) for k, v in col.items()], MISSING, MISSING)
        if op_or_val is MISSING:
            raise DbError("where() needs a column and a value")
        name = self._ident(col)
        if val is MISSING:
            op, val = "=", op_or_val
        else:
            op = " ".join(str(op_or_val).upper().split())
        if op not in _OPERATORS:
            # A mistake (or input reaching the query), never "="
            raise DbError(f"Unsupported where operator {str(op_or_val)[:20]!r}")
        if val is None and op in ("=", "!=", "<>"):
            return self._push_where(conj, f"{name} IS {'' if op == '=' else 'NOT '}NULL")
        if op in ("IN", "NOT IN"):
            values = list(val) if isinstance(val, (list, tuple, set, frozenset)) else [val]
            if not values:
                return self._push_where(conj, "1 = 0" if op == "IN" else "1 = 1")
            return self._push_where(conj, f"{name} {op} ({', '.join('?' for _ in values)})", *values)
        return self._push_where(conj, f"{name} {op} ?", val)

    @staticmethod
    def _equals(q: Query, col: str, val: Any) -> None:
        q.where_in(col, val) if isinstance(val, (list, tuple, set, frozenset)) else q.where(col, val)

    def _join(self, kind: str, table: str, left: str, op: str, right: str) -> Query:
        self._joins.append(
            f"{kind} JOIN {self._conn.quote_ident(table)} ON {self._ident(left)} {self._comparison(op)} {self._ident(right)}"
        )
        return self

    @staticmethod
    def _comparison(op: str) -> str:
        if str(op).strip() not in _COMPARISONS:
            raise DbError(f"Unsupported operator {str(op)[:20]!r}")
        return str(op).strip()

    def _ident(self, name: Any) -> str:
        """A column, with its table when it has one: "title", "posts.title", "posts.*"."""
        return ".".join("*" if p.strip() == "*" else self._conn.quote_ident(p) for p in str(name).split("."))

    def _expression(self, expr: str) -> str:
        """A column, or COUNT(*) / SUM(col) / AVG / MIN / MAX."""
        m = _AGGREGATE_RE.fullmatch(str(expr))
        if not m:
            return self._ident(expr)
        inner = "*" if m.group(3) == "*" else self._ident(m.group(3))
        return f"{m.group(1).upper()}({'DISTINCT ' if m.group(2) else ''}{inner})"

    def _select_list(self) -> str:
        out = []
        for c in self._cols:
            expr, *name = _AS_RE.split(c, maxsplit=1)
            out.append(f"{self._expression(expr)} AS {self._conn.quote_ident(name[0])}" if name else self._expression(c))
        return ", ".join(out)

    def _hidden_names(self) -> set[str]:
        """The hidden columns, and the names this query gives them (password_hash AS x)."""
        hide = set(self._hidden)
        for c in self._cols if hide else ():
            expr, *name = _AS_RE.split(c, maxsplit=1)
            m = _AGGREGATE_RE.fullmatch(expr)
            source = IDENT_RE.sub("", (m.group(3) if m else expr).split(".")[-1]).lower()
            if source in self._hidden:
                # (A database names MAX(password) itself, so an aggregate needs its whole text hidden too)
                hide.add(IDENT_RE.sub("", name[0]).lower() if name else expr.strip().lower())
                if m and not name:
                    raise DbError(f"{source} is a hidden column of {self._table}")
        return hide

    def _conditions(self) -> str:
        return " ".join(sql if i == 0 else f"{conj} {sql}" for i, (conj, sql) in enumerate(self._wheres))

    def _where_sql(self) -> str:
        own = self._conditions()
        col = getattr(self._model, "_soft_delete_column", lambda: None)()
        scope = ""
        if col and self._trashed != "with":
            name = self._ident(f"{self._table}.{col}") if self._joins else self._conn.quote_ident(col)
            scope = f"{name} IS {'NOT ' if self._trashed == 'only' else ''}NULL"
        if own and scope and any(conj == "OR" for conj, _ in self._wheres):
            # `a OR b AND deleted_at IS NULL` would let deleted rows through
            own = f"({own})"
        both = " AND ".join(s for s in (own, scope) if s)
        return f" WHERE {both}" if both else ""

    def _from_sql(self) -> str:
        sql = f" FROM {self._conn.quote_ident(self._table)}"
        sql += "".join(f" {j}" for j in self._joins) + self._where_sql()
        if self._groups:
            sql += f" GROUP BY {', '.join(self._groups)}"
        if self._havings:
            sql += f" HAVING {' AND '.join(self._havings)}"
        return sql

    def _all_params(self) -> list[Any]:
        return self._params + self._having_params

    def _build_select_sql(self) -> str:
        sql = f"SELECT {'DISTINCT ' if self._distinct else ''}{self._select_list()}{self._from_sql()}"
        if self._orders:
            sql += " ORDER BY " + ", ".join(self._orders)
        limit = self._limit_val
        if limit is None and self._offset_val is not None:
            # SQLite and MySQL take OFFSET only after a LIMIT: one that keeps every row
            limit = {"sqlite": -1, "mysql": 18446744073709551615}.get(self._conn.dialect)
        if limit is not None:
            sql += f" LIMIT {limit}"
        if self._offset_val is not None:
            sql += f" OFFSET {self._offset_val}"
        return sql + (" FOR UPDATE" if self._lock else "")

    def _aggregate(self, function: str, col: str) -> Any:
        if not _AGGREGATE_RE.fullmatch(f"{function}({col})") or col.strip() == "*":
            raise DbError(f"{function.lower()}() needs a column name")
        if IDENT_RE.sub("", col.split(".")[-1]).lower() in self._hidden:
            raise DbError(f"{col} is a hidden column of {self._table}")
        self._record_read()
        row = self._conn.query_one(f"SELECT {self._expression(f'{function}({col})')} AS lyn_agg{self._from_sql()}", self._all_params())
        return row["lyn_agg"] if row else None

    def _only_wheres(self, what: str) -> None:
        """A join, group, limit or offset would be left out of an UPDATE or DELETE, which then changes too many rows."""
        for name, used in (("join", self._joins), ("group_by", self._groups), ("having", self._havings)):
            if used:
                raise DbError(f"{what}() can't follow {name}(): pick the rows with where (for example by id)")
        for name, number in (("limit", self._limit_val), ("offset", self._offset_val)):
            if number is not None:
                raise DbError(f"{what}() can't follow {name}(): pick the rows with where (for example by id)")
