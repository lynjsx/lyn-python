"""Where live() events go when the app is more than one process: a table, or Redis. Every process that uses the same one
hears the others' events: web workers, `lynpy queue:work`, cron scripts.

A transport has `publish(channel, payload, ts) -> id`, `cursor()`, `since(after, channels, upto=None, limit=...)` (all
channels when None) and `recent(limit)`. Ids only ever grow, also when the server starts again, the table is a new one or
Redis was emptied: a page that is open asks for what is newer than the last it has seen. So an id is the clock's
milliseconds, or one more than the last. Studio's Live Hub also asks for `listing(events, among)`: the
newest `events` events, each payload as the start of its JSON text, and the channels of the newest `among`.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

from .._json import dumps as json_dumps

log = logging.getLogger("lyn")

Event = dict[str, Any]  # {"id", "channel", "payload", "ts"}


def clock() -> int:
    """Now, in milliseconds."""
    return time.time_ns() // 1_000_000


def _decode(text: Any) -> Any:
    try:
        return None if text in (None, "") else json.loads(text)
    except (TypeError, ValueError):
        return None


# More of an event's payload than this isn't read for Studio, which shows less
LISTED_TEXT = 9 * 1024


def listed_text(payload: Any) -> str:
    """The start of a payload's JSON text, for Studio."""
    return json_dumps(payload, ensure_ascii=False)[:LISTED_TEXT]


def _listed_row(text: Any) -> str:
    """The same of a text as the table has it: with its letters instead of `\\u00e9`, unless it was cut."""
    if text is None or len(str(text)) >= LISTED_TEXT:
        return "null" if text is None else str(text)
    try:
        return listed_text(json.loads(text))
    except (TypeError, ValueError):
        return str(text)


class DatabaseTransport:
    """Events in the table `_lyn_live_events` of a Db connection, kept for `retention` seconds."""

    TABLE = "_lyn_live_events"

    def __init__(self, connection: str = "default", *, retention: int = 3600) -> None:
        self._name = str(connection)
        self._retention = int(retention)
        self._ready: Any = None
        self._last_prune = 0.0

    def _conn(self) -> Any:
        from ..db import Db

        conn = Db.connection(self._name)
        if self._ready is not conn:
            if not conn.has_table(self.TABLE):
                Db.Schema(conn).create_missing(self.TABLE, self._columns)
                self._start_at_the_clock(conn)
            if not conn.in_transaction():  # (a rollback would take the new table away again)
                self._ready = conn
        return conn

    @staticmethod
    def _columns(t: Any) -> None:
        t.id()
        t.string("channel", 190)
        t.long_text("payload").nullable()
        t.big_integer("created_at").index()
        t.index("channel", "id")

    def _start_at_the_clock(self, conn: Any) -> None:
        """PostgreSQL and MySQL number the rows themselves (SQLite: see _insert)."""
        if conn.dialect == "postgres":
            conn.query(f"SELECT setval(pg_get_serial_sequence('{self.TABLE}', 'id'), ?)", [clock()])
        elif conn.dialect == "mysql":  # (which commits an open transaction, as the CREATE TABLE before it did)
            conn.execute(f"ALTER TABLE {conn.quote_ident(self.TABLE)} AUTO_INCREMENT = {clock()}")

    def publish(self, channel: str, payload: Any, ts: int, *, written_on: Any = None) -> int:
        """`written_on`: the connection of the write that this tells of, when it is done and committed."""
        from ..db import Db, LiveNotice

        conn = Db.connection(self._name)
        row = {"channel": channel, "payload": None if payload is None else json_dumps(payload), "created_at": int(ts)}
        with conn._lock:  # (another thread's transaction isn't this event's)
            if conn.in_transaction():
                # Its number would be taken now and seen only after the commit, when readers may be past it. (Not seen at
                # all after a rollback: what it tells of didn't happen, unless that was a write on another connection.)
                wait = conn.after_commit if written_on is None or written_on is conn else conn.after_transaction
                wait(LiveNotice(channel, lambda: self._insert(row)))
                return 0
            return self._insert(row)

    def _insert(self, row: dict[str, Any]) -> int:
        conn = self._conn()
        if conn.dialect == "sqlite":
            # In one step with the clock: AUTOINCREMENT alone begins at 1 again in a new database
            table = conn.quote_ident(self.TABLE)
            new_id = conn.insert(
                f"INSERT INTO {table} (id, channel, payload, created_at) "
                "VALUES (MAX(?, (SELECT COALESCE(MAX(seq), 0) + 1 FROM sqlite_sequence WHERE name = ?)), ?, ?, ?)",
                [clock(), self.TABLE, row["channel"], row["payload"], row["created_at"]],
            )
        else:
            new_id = conn.table(self.TABLE).insert(row)
        if time.time() - self._last_prune >= 60:
            self._last_prune = time.time()
            try:
                conn.table(self.TABLE).where("created_at", "<", int(time.time()) - self._retention).delete()
            except Exception:
                log.exception("old live events can't be removed")  # (the new one is stored)
        return int(new_id)

    def cursor(self) -> int:
        return int(self._conn().table(self.TABLE).max("id") or 0)

    def since(self, after: int, channels: list[str] | None, upto: int | None = None, limit: int = 200) -> list[Event]:
        q = self._conn().table(self.TABLE).where("id", ">", int(after))
        if upto is not None:
            q.where("id", "<=", int(upto))
        if channels is not None:
            q.where_in("channel", channels)
        return [self._event(r) for r in q.order_by("id").limit(limit).get()]

    def recent(self, limit: int) -> list[Event]:
        return [self._event(r) for r in self._conn().table(self.TABLE).order_by("id", "desc").limit(limit).get()]

    def shared(self) -> bool:
        """Whether other processes see the same events: not in a SQLite database that is in this one's memory."""
        from ..db import Db

        conn = Db.connection(self._name)
        return conn.native is not None or conn.path != ":memory:"

    def listing(self, events: int, among: int) -> tuple[list[Event], list[str]]:
        """Makes nothing: without the table there are no events."""
        from ..db import Db

        conn = Db.connection(self._name)
        if not conn.has_table(self.TABLE):
            return [], []
        table = conn.quote_ident(self.TABLE)
        rows = conn.query(
            f"SELECT id, channel, SUBSTR(payload, 1, {LISTED_TEXT}) AS payload, created_at FROM {table} ORDER BY id DESC LIMIT {int(events)}"
        )
        names = conn.query(f"SELECT channel FROM {table} ORDER BY id DESC LIMIT {int(among)}")
        found = [
            {"id": int(r["id"]), "channel": str(r["channel"]), "payload": _listed_row(r["payload"]), "ts": int(r["created_at"])}
            for r in rows
        ]
        return found, [str(r["channel"]) for r in names]

    @staticmethod
    def _event(row: dict[str, Any]) -> Event:
        return {"id": int(row["id"]), "channel": str(row["channel"]), "payload": _decode(row["payload"]), "ts": int(row["created_at"])}


class RedisTransport:
    """The last `max_events` events in a Redis sorted set (`store`: a Cache.RedisStore)."""

    # In one step: a reader that sees an event has seen every one numbered before it.
    _PUBLISH = (
        "local id = redis.call('INCR', KEYS[1]) "
        "if id < tonumber(ARGV[3]) then id = tonumber(ARGV[3]) redis.call('SET', KEYS[1], ARGV[3]) end "
        "id = string.format('%.0f', id) "
        "redis.call('ZADD', KEYS[2], id, id .. ' ' .. ARGV[1]) "
        "redis.call('ZREMRANGEBYRANK', KEYS[2], 0, -1 - tonumber(ARGV[2])) "
        "return tonumber(id)"
    )

    def __init__(self, store: Any, *, max_events: int = 1000) -> None:
        self._store = store
        self._max = int(max_events)
        self._cursor_key = store.prefix + "live:cursor"
        self._events_key = store.prefix + "live:events"

    def publish(self, channel: str, payload: Any, ts: int) -> int:
        body = json_dumps({"channel": channel, "payload": payload, "ts": int(ts)})
        return int(self._store.command("EVAL", self._PUBLISH, "2", self._cursor_key, self._events_key, body, str(self._max), str(clock())))

    def cursor(self) -> int:
        return int(self._store.command("GET", self._cursor_key) or 0)

    def since(self, after: int, channels: list[str] | None, upto: int | None = None, limit: int = 200) -> list[Event]:
        end = "+inf" if upto is None else str(int(upto))
        rows = self._store.command("ZRANGEBYSCORE", self._events_key, f"({int(after)}", end) or []
        events = map(self._event, rows)
        return [e for e in events if channels is None or e["channel"] in channels][:limit]

    def recent(self, limit: int) -> list[Event]:
        return [self._event(r) for r in self._store.command("ZREVRANGE", self._events_key, "0", str(int(limit) - 1)) or []]

    def shared(self) -> bool:
        return True

    def listing(self, events: int, among: int) -> tuple[list[Event], list[str]]:
        found = self.recent(among)
        return [{**e, "payload": listed_text(e["payload"])} for e in found[:events]], [e["channel"] for e in found]

    @staticmethod
    def _event(text: str) -> Event:
        number, _, body = text.partition(" ")
        return {"id": int(number), **json.loads(body)}
