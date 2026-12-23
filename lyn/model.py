"""Models: `class Post(Db.Model)` reads and writes the rows of one table, as dicts, and tells live() subscribers.

    class Post(Db.Model):
        fillable = ("title", "user_id")
        user = Db.belongs_to()                      # posts.user_id -> users.id
        comments = Db.has_many()                    # comments.post_id -> posts.id
        tags = Db.has_many(through="post_tags")     # post_tags.post_id / post_tags.tag_id

    Post.with_("user", "comments.author").where("status", "published").get()
"""

from __future__ import annotations

import copy
import json
import re
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Callable, Iterable, Iterator

from ._dialects import IDENT_RE, DbError
from .query import MISSING, Query
from .runtime.live_hub import LiveHub

if TYPE_CHECKING:
    from .db import Connection

# Never in the rows a model returns, whatever its `hidden` says
_PASSWORD_COLUMNS = ("password", "password_hash")


def column_name(name: Any) -> str:
    """As the SQL reads it (letters, digits and _), lower case: " role", "ROLE" and "ro-le" all name the column role."""
    return IDENT_RE.sub("", str(name)).lower()


def snake(name: str) -> str:
    """BlogPost -> blog_post"""
    return re.sub(r"(?<=[a-z\d])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", "_", str(name)).lower()


def singular(word: str) -> str:
    for end, new in (("ies", "y"), ("sses", "ss"), ("xes", "x"), ("ches", "ch"), ("shes", "sh"), ("ss", "ss"), ("s", "")):
        if word.endswith(end) and len(word) > len(end):
            return word[: -len(end)] + new
    return word


def plural(word: str) -> str:
    if re.search(r"[^aeiou]y$", word):
        return word[:-1] + "ies"
    return word + ("es" if re.search(r"(s|x|ch|sh)$", word) else "s")


@dataclass
class Relation:
    """What belongs_to(), has_one() and has_many() give: how to find the rows related to a row."""

    kind: str
    model: Any = None
    foreign_key: str | None = None
    through: str | None = None
    related_key: str | None = None
    name: str = ""
    owner: Any = None

    def __set_name__(self, owner: Any, name: str) -> None:
        self.owner, self.name = owner, name

    def target(self) -> Any:
        """The other model: the class given, or one named as given, or as the relation ("comments" -> Comment)."""
        if isinstance(self.model, type):
            return self.model
        word = singular(self.name) if self.kind == "has_many" else self.name
        wanted = str(self.model or "".join(p.capitalize() for p in word.split("_")))
        found = Model._known.get(wanted) or {}
        target = found.get(self.owner.__module__) or next(reversed(found.values()), None)
        if target is None:
            raise DbError(
                f"The relation {self.name} of {self.owner.__name__} needs the model {wanted}: define it, or name it: "
                f'{self.name} = Db.{self.kind}("OtherModel")'
            )
        return target


def belongs_to(model: Any = None, *, foreign_key: str | None = None) -> Relation:
    """This row holds the other's id: `user = Db.belongs_to()` reads posts.user_id -> users.id."""
    return Relation("belongs_to", model, foreign_key)


def has_one(model: Any = None, *, foreign_key: str | None = None) -> Relation:
    return Relation("has_one", model, foreign_key)


def has_many(
    model: Any = None, *, foreign_key: str | None = None, through: str | None = None, related_key: str | None = None
) -> Relation:
    """The others hold this row's id: `comments = Db.has_many()`. With `through`, a table between the two holds both:
    `tags = Db.has_many(through="post_tags")` (its other column, tag_id, is `related_key`)."""
    return Relation("has_many", model, foreign_key, through, related_key)


def _read_datetime(val: Any) -> Any:
    return val if isinstance(val, datetime) else datetime.fromisoformat(re.sub(r"Z$", "+00:00", str(val).strip()))


# casts: how a column is read. (Writing is the other way round: see Model._write_value.)
_CASTS: dict[str, Callable[[Any], Any]] = {
    "int": int,
    "float": float,
    "str": str,
    "bool": lambda v: v.strip().lower() not in ("", "0", "f", "false", "no", "off") if isinstance(v, str) else bool(v),
    "decimal": lambda v: v if isinstance(v, Decimal) else Decimal(str(v)),
    "json": lambda v: json.loads(v) if isinstance(v, (str, bytes, bytearray)) else v,
    "datetime": _read_datetime,
    "date": lambda v: v if type(v) is date else _read_datetime(v).date(),
}


class Model:
    """A table's rows, as dicts, with live() read-tracking and broadcasts."""

    table_name: str = ""
    live_channel: str | None = None
    connection_name: str = "default"
    # Columns create()/update_by_id() may write from a dict. Set this (or `guarded`) on every model.
    fillable: tuple[str, ...] | list[str] | None = None
    # Columns create()/update_by_id() never write from a dict. "*" (the default) refuses every column, so a
    # model that sets neither list can't be written from a request by mistake; `guarded = ()` opens it fully.
    guarded: tuple[str, ...] | list[str] = ("*",)
    # Columns left out of every row the model returns. Password columns always are: to check a password, read the
    # row with Db.table("users").
    hidden: tuple[str, ...] | list[str] = ()
    # {"options": "json", "active": "bool"}: int, float, str, bool, decimal, json, datetime, date
    casts: dict[str, str] = {}
    # True (the column deleted_at) or a column's name: destroy() marks the row, and queries leave marked rows out
    soft_deletes: bool | str = False
    # create() sets created_at and updated_at, update_by_id() sets updated_at (UTC)
    timestamps: bool = False

    _known: dict[str, dict[str, Any]] = {}

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        unknown = set(map(str, cls.casts.values())) - set(_CASTS)
        if unknown:
            raise DbError(f"{cls.__name__}.casts: unknown type {', '.join(sorted(unknown))} (use {', '.join(_CASTS)})")
        same = Model._known.setdefault(cls.__name__, {})
        same.pop(cls.__module__, None)  # the newest last: a .lynpy file loads again when it is edited
        same[cls.__module__] = cls

    # --- mass assignment ---

    @classmethod
    def _assignable(cls, attrs: dict[str, Any]) -> dict[str, Any]:
        """`attrs` checked against `fillable` / `guarded`, by the column name each key really writes.

        Keys are compared after the same clean-up `quote_ident` applies, so `" is_admin"` or `"is-admin"` count as
        `is_admin`. A refused key raises DbError rather than being dropped without a word.
        """
        if not isinstance(attrs, dict):
            raise DbError("Model attributes must be a dict")
        guarded = {column_name(c) if c != "*" else "*" for c in (cls.guarded or ())}
        fillable = None if cls.fillable is None else {column_name(c) for c in cls.fillable}
        if fillable is None and "*" in guarded:
            raise DbError(
                f"{cls.__name__} sets neither `fillable` nor `guarded`: list the columns create()/update_by_id() "
                "may write in `fillable` (or set `guarded = ()` to allow every column)"
            )
        out: dict[str, Any] = {}
        seen: set[str] = set()
        for key, val in attrs.items():
            col = IDENT_RE.sub("", str(key))
            low = col.lower()
            if not col:
                raise DbError(f"Invalid column name {key!r}")
            if low in seen:
                raise DbError(f"Column '{col}' given twice")
            if low in guarded or (fillable is not None and low not in fillable):
                raise DbError(f"Column '{col}' is not mass-assignable on {cls.__name__}")
            seen.add(low)
            out[col] = cls._write_value(col, val)
        return out

    @classmethod
    def _write_value(cls, col: str, val: Any) -> Any:
        kind = cls.casts.get(col)
        if val is None or kind is None:
            return val
        if kind == "json":
            return json.dumps(val)
        if kind == "bool":
            val = _CASTS["bool"](val)
            return val if _connection_of(cls).dialect == "postgres" else int(val)
        if kind == "decimal":
            return str(Decimal(str(val)))
        if isinstance(val, datetime):
            if val.tzinfo is not None:
                val = val.astimezone(timezone.utc).replace(tzinfo=None)
            return val.isoformat(" ")
        return val.isoformat() if isinstance(val, date) else val

    @classmethod
    def _cast_row(cls, row: dict[str, Any]) -> dict[str, Any]:
        for col, kind in cls.casts.items():
            if row.get(col) is not None:
                row[col] = _CASTS[kind](row[col])
        return row

    # --- names ---

    @classmethod
    def _table(cls) -> str:
        return cls.table_name or f"{cls.__name__.lower()}s"

    @classmethod
    def _hidden_columns(cls) -> list[str]:
        from .auth import Auth

        return [*map(column_name, cls.hidden), *_PASSWORD_COLUMNS, column_name(Auth.password_column())]

    @classmethod
    def _soft_delete_column(cls) -> str | None:
        if not cls.soft_deletes:
            return None
        return "deleted_at" if cls.soft_deletes is True else IDENT_RE.sub("", str(cls.soft_deletes))

    @classmethod
    def relations(cls) -> dict[str, Relation]:
        return {n: r for k in reversed(cls.__mro__) for n, r in vars(k).items() if isinstance(r, Relation)}

    @classmethod
    def _relation(cls, name: str) -> Relation:
        found = cls.relations()
        if name not in found:
            raise DbError(f"{cls.__name__} has no relation {name} (it has: {', '.join(found) or 'none'})")
        return found[name]

    @classmethod
    def _own_key(cls) -> str:
        return f"{snake(cls.__name__)}_id"

    # --- reading ---

    @classmethod
    def query(cls) -> Query:
        if cls.live_channel:
            LiveHub.record_read(cls.live_channel)
        return Query(_connection_of(cls), cls._table(), model=cls).hide(cls._hidden_columns())

    @classmethod
    def all(cls) -> list[dict[str, Any]]:
        return cls.query().get()

    @classmethod
    def find(cls, row_id: Any) -> dict[str, Any] | None:
        return cls.query().where("id", row_id).first()

    @classmethod
    def where(cls, col: Any, op_or_val: Any = MISSING, val: Any = MISSING) -> Query:
        return cls.query().where(col, op_or_val, val)

    @classmethod
    def with_(cls, *relations: str) -> Query:
        """A query that also loads these relations into its rows: `Post.with_("user", "comments.author").get()`."""
        return cls.query().with_(*relations)

    @classmethod
    def with_trashed(cls) -> Query:
        return cls.query().with_trashed()

    @classmethod
    def only_trashed(cls) -> Query:
        return cls.query().only_trashed()

    @classmethod
    def related(cls, row: dict[str, Any], name: str) -> Query:
        """A query for the rows related to one row: `Post.related(post, "comments").order_by("id").get()`."""
        rel = cls._relation(name)
        target = rel.target()
        if rel.kind == "belongs_to":
            return target.where("id", cls._key(row, rel.foreign_key or f"{name}_id", name))
        key = cls._key(row, "id", name)
        if rel.through:
            return cls._pivot_query(rel, target, [key])
        return target.where(rel.foreign_key or cls._own_key(), key)

    @classmethod
    def load_relations(cls, rows: list[dict[str, Any]], names: Iterable[str]) -> list[dict[str, Any]]:
        """Puts the named relations into rows: what with_() does, with one query per relation."""
        wanted: dict[str, list[str]] = {}
        for path in names:
            name, _, rest = str(path).partition(".")
            nested = wanted.setdefault(name, [])
            if rest:
                nested.append(rest)
        for name, nested in wanted.items():
            rel = cls._relation(name)
            target = rel.target()
            one = rel.kind == "belongs_to"
            local = (rel.foreign_key or f"{name}_id") if one else "id"
            foreign = "lyn_pivot_key" if rel.through else "id" if one else rel.foreign_key or cls._own_key()
            keys = list(dict.fromkeys(k for k in (cls._key(r, local, name) for r in rows) if k is not None))
            by_key: dict[str, list[dict[str, Any]]] = {}
            for i in range(0, len(keys), 500):
                part = keys[i : i + 500]
                q = cls._pivot_query(rel, target, part) if rel.through else target.query().where_in(foreign, part)
                found = (q.with_(*nested) if nested else q).get()
                for r in found:
                    by_key.setdefault(str(r.pop(foreign) if rel.through else r[foreign]), []).append(r)
            for row in rows:
                matches = by_key.get(str(row[local]), []) if row[local] is not None else []
                row[name] = matches if rel.kind == "has_many" else (matches[0] if matches else None)
        return rows

    @classmethod
    def _pivot_query(cls, rel: Relation, target: Any, keys: list[Any]) -> Query:
        own = f"{rel.through}.{rel.foreign_key or cls._own_key()}"
        other = f"{rel.through}.{rel.related_key or singular(rel.name) + '_id'}"
        table = target._table()
        return (
            target.query()
            .select(f"{table}.*", f"{own} AS lyn_pivot_key")
            .join(str(rel.through), other, "=", f"{table}.id")
            .where_in(own, keys)
        )

    @staticmethod
    def _key(row: dict[str, Any], column: str, relation: str) -> Any:
        if column not in row:
            raise DbError(f"The relation {relation} needs the column {column}: add it to select()")
        return row[column]

    # --- writing ---

    @classmethod
    def create(cls, attrs: dict[str, Any]) -> dict[str, Any]:
        attrs = cls._assignable(attrs)
        if cls.timestamps:
            now = _stamp()
            attrs = {"created_at": now, "updated_at": now, **attrs}
        row_id = cls._writer().insert(attrs)
        cls._broadcast("create", row_id)
        found = cls.find(row_id) if row_id else None
        if found is not None:
            return found
        hide = cls._hidden_columns()
        return {k: v for k, v in attrs.items() if column_name(k) not in hide}

    @classmethod
    def update_by_id(cls, row_id: Any, attrs: dict[str, Any]) -> dict[str, Any] | None:
        attrs = cls._assignable(attrs)
        if attrs and cls.timestamps:
            attrs = {"updated_at": _stamp(), **attrs}
        cls._writer().where("id", row_id).update(attrs)
        cls._broadcast("update", row_id)
        return cls.find(row_id)

    @classmethod
    @contextmanager
    def edit(cls, row_id: Any) -> Iterator[dict[str, Any]]:
        """Changes a row, and writes only the columns that are different at the end of the block (nothing, and no live
        event, when none is): `with Post.edit(post_id) as post: post["title"] = post["title"].strip()`."""
        row = cls.find(row_id)
        if row is None:
            raise DbError(f"{cls.__name__} {row_id!r} doesn't exist")
        before = copy.deepcopy(row)
        yield row
        changed = {col: new for col, (_, new) in cls.changes(before, row).items()}
        if changed:
            cls.update_by_id(row_id, changed)

    @staticmethod
    def changes(before: dict[str, Any], after: dict[str, Any]) -> dict[str, tuple[Any, Any]]:
        """`{column: (before, after)}` of the columns two versions of a row differ in."""
        return {k: (before.get(k), v) for k, v in after.items() if k not in before or before[k] != v}

    @classmethod
    def destroy(cls, row_id: Any) -> bool:
        row = cls._writer().where("id", row_id)
        col = cls._soft_delete_column()
        row.update({col: _stamp()}) if col else row.delete()
        cls._broadcast("delete", row_id)
        return True

    @classmethod
    def restore(cls, row_id: Any) -> dict[str, Any] | None:
        """Brings back a row that destroy() marked."""
        col = cls._soft_delete_column()
        if not col:
            raise DbError(f"{cls.__name__} has no soft_deletes")
        cls._writer().only_trashed().where("id", row_id).update({col: None})
        cls._broadcast("restore", row_id)
        return cls.find(row_id)

    @classmethod
    def force_delete(cls, row_id: Any) -> bool:
        """Deletes the row itself, marked or not."""
        cls._writer().with_trashed().where("id", row_id).delete()
        cls._broadcast("delete", row_id)
        return True

    @classmethod
    def _writer(cls) -> Query:
        q = Query(_connection_of(cls), cls._table(), model=cls)
        q._notify = False  # _broadcast says it, with the row's id
        return q

    @classmethod
    def _broadcast(cls, action: str, row_id: Any) -> None:
        from .db import LiveNotice

        conn = _connection_of(cls)
        if cls.live_channel != cls._table():
            conn.table_changed(cls._table())
        if cls.live_channel:
            channel, payload = cls.live_channel, {"action": action, "id": row_id}
            # Inside a transaction the write isn't visible yet (and may roll back): notify once it has committed
            conn.after_commit(LiveNotice(channel, lambda: LiveHub.notify_written(channel, conn, payload)))


def _connection_of(model: Any) -> Connection:
    from .db import Db

    return Db.connection(model.connection_name)


def _stamp() -> str:
    """Now, in UTC, as databases read it: 2026-12-18 09:30:00"""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
