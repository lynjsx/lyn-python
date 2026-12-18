"""Where live() events go when the app is more than one process: a table, or Redis. Every process that uses the same one
hears the others' events: web workers, `lynpy queue:work`, cron scripts.

A transport has `publish(channel, payload, ts) -> id`, `cursor()`, `since(after, channels, upto=None, limit=...)` (all
channels when None) and `recent(limit)`; ids only ever grow.
"""

from __future__ import annotations

import json
import time
from typing import Any

from .._json import dumps as json_dumps

Event = dict[str, Any]  # {"id", "channel", "payload", "ts"}


def _decode(text: Any) -> Any:
    try:
        return None if text in (None, "") else json.loads(text)
    except (TypeError, ValueError):
        return None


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
            Db.Schema(conn).create_missing(self.TABLE, self._columns)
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

    def publish(self, channel: str, payload: Any, ts: int) -> int:
        conn = self._conn()
        row = {"channel": channel, "payload": None if payload is None else json_dumps(payload), "created_at": int(ts)}
        if conn.in_transaction():
            # Its number would be taken now and seen only after the commit, when readers may be past it. (Not seen at
            # all after a rollback: what it tells of didn't happen.)
            conn.after_commit(lambda: self._insert(conn, row))
            return 0
        return self._insert(conn, row)

    def _insert(self, conn: Any, row: dict[str, Any]) -> int:
        new_id = int(conn.table(self.TABLE).insert(row))
        if time.time() - self._last_prune >= 60:
            self._last_prune = time.time()
            conn.table(self.TABLE).where("created_at", "<", int(time.time()) - self._retention).delete()
        return new_id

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

    @staticmethod
    def _event(row: dict[str, Any]) -> Event:
        return {"id": int(row["id"]), "channel": str(row["channel"]), "payload": _decode(row["payload"]), "ts": int(row["created_at"])}


class RedisTransport:
    """The last `max_events` events in a Redis sorted set (`store`: a Cache.RedisStore)."""

    # In one step: a reader that sees an event has seen every one numbered before it.
    _PUBLISH = (
        "local id = redis.call('INCR', KEYS[1]) "
        "redis.call('ZADD', KEYS[2], id, id .. ' ' .. ARGV[1]) "
        "redis.call('ZREMRANGEBYRANK', KEYS[2], 0, -1 - tonumber(ARGV[2])) "
        "return id"
    )

    def __init__(self, store: Any, *, max_events: int = 1000) -> None:
        self._store = store
        self._max = int(max_events)
        self._cursor_key = store.prefix + "live:cursor"
        self._events_key = store.prefix + "live:events"

    def publish(self, channel: str, payload: Any, ts: int) -> int:
        body = json_dumps({"channel": channel, "payload": payload, "ts": int(ts)})
        return int(self._store.command("EVAL", self._PUBLISH, "2", self._cursor_key, self._events_key, body, str(self._max)))

    def cursor(self) -> int:
        return int(self._store.command("GET", self._cursor_key) or 0)

    def since(self, after: int, channels: list[str] | None, upto: int | None = None, limit: int = 200) -> list[Event]:
        end = "+inf" if upto is None else str(int(upto))
        rows = self._store.command("ZRANGEBYSCORE", self._events_key, f"({int(after)}", end) or []
        events = map(self._event, rows)
        return [e for e in events if channels is None or e["channel"] in channels][:limit]

    def recent(self, limit: int) -> list[Event]:
        return [self._event(r) for r in self._store.command("ZREVRANGE", self._events_key, "0", str(int(limit) - 1)) or []]

    @staticmethod
    def _event(text: str) -> Event:
        number, _, body = text.partition(" ")
        return {"id": int(number), **json.loads(body)}
