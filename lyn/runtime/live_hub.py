"""Realtime `live()` subscription hub supporting:
- Deny-by-default channel authorization (`LiveHub.channel("orders", guard)`)
- Automatic table/model channel tracking during SSR (`LiveHub.track_channels(...)`)
- Monotonic cursor log + ETag 304 for fast multiplexed polling
- Native Server-Sent Events (SSE) stream (`GET /_lyn/live?stream=1`)
- Events in this process's memory, or shared by all of the app's processes (`Live.use_database()`, `Live.use_redis()`)
"""

from __future__ import annotations

import hashlib
import inspect
import logging
import queue
import re
import threading
import time
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Callable

from .live_transports import DatabaseTransport, RedisTransport, clock, listed_text

log = logging.getLogger("lyn")

_live_reads: ContextVar[list[str] | None] = ContextVar("lyn_live_reads", default=None)
# The number that the live values of the page being rendered begin at; None: not taken yet
_page_start: ContextVar[int | None] = ContextVar("lyn_live_page_start", default=None)


@dataclass
class LiveEvent:
    id: int
    channel: str
    payload: Any
    ts: int

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "channel": self.channel, "payload": self.payload, "ts": self.ts}


class LiveHub:
    MAX_EVENTS = 1000
    _lock = threading.Lock()
    _guards: dict[str, Callable[..., Any]] = {}
    _events: list[LiveEvent] = []
    # The newest event's number. Events in memory are numbered by the clock (milliseconds), so that they go on when the
    # server has started again: an open page asks for what is newer than the last it has seen
    _cursor: int = 0
    # What came up to this number isn't known here: before this process began, or older than the kept events
    _known_from: int = 0
    _sse_queues: list[queue.Queue[LiveEvent]] = []
    # Where events go when the app is several processes (see live_transports.py); None: this process's memory
    _transport: Any = None
    # Seconds between two looks at the transport, by the one thread that feeds this process's streams
    POLL_INTERVAL = 0.25
    _pump: threading.Thread | None = None
    _wake = threading.Event()

    @classmethod
    def reset(cls) -> None:
        with cls._lock:
            cls._guards = {}
            cls._events = []
            cls._cursor = cls._known_from = 0
            cls._sse_queues = []
            cls._transport = None
            cls._pump = None

    @classmethod
    def use_transport(cls, transport: Any) -> None:
        """Where events go: every process of the app must use the same one (None: this process's memory)."""
        with cls._lock:
            cls._transport = transport
            cls._pump = None

    @classmethod
    def use_database(cls, connection: str = "default", *, retention: int = 3600) -> None:
        """Shares events through a table of a Db connection: a job in `lynpy queue:work` updates open pages."""
        cls.use_transport(DatabaseTransport(connection, retention=retention))

    @classmethod
    def use_redis(cls, store: Any = None, **options: Any) -> None:
        """Shares events through Redis: `Live.use_redis(host="127.0.0.1")`, or a Cache.RedisStore you have."""
        from ..cache import RedisStore

        cls.use_transport(RedisTransport(store or RedisStore(**options)))

    @classmethod
    def channel(cls, pattern: str, guard: Callable[..., Any] | None = None) -> None:
        with cls._lock:
            cls._guards[str(pattern)] = guard if guard is not None else (lambda _user=None, _ch=None: True)

    @classmethod
    def authorized(cls, channel_name: str, user: Any = None) -> bool:
        guard = cls._guard_for(str(channel_name))
        return guard is not None and cls._invoke_guard(guard, user, str(channel_name))

    @classmethod
    def has_channel(cls, channel_name: str) -> bool:
        """Whether the app registered this channel, by its name or a pattern."""
        return cls._guard_for(str(channel_name)) is not None

    @classmethod
    def _guard_for(cls, ch: str) -> Callable[..., Any] | None:
        with cls._lock:
            guards = dict(cls._guards)
        if ch in guards:
            return guards[ch]
        for pattern, guard in guards.items():
            if "*" in pattern and re.fullmatch(re.escape(pattern).replace(r"\*", "[^:]+"), ch):
                return guard
        return None

    @classmethod
    def notify_written(cls, channel_name: str, conn: Any, payload: Any = None) -> None:
        """notify() for a write that is done and committed on `conn`: a transaction that is open where the events are kept
        doesn't take it back."""
        transport = cls._transport
        if isinstance(transport, DatabaseTransport):
            transport.publish(str(channel_name), payload, int(time.time()), written_on=conn)
            cls._wake.set()
        else:
            cls.notify(channel_name, payload)

    @classmethod
    def _begin(cls) -> None:
        """(With the lock held.) The number that this process begins at."""
        if not cls._cursor:
            cls._cursor = cls._known_from = clock()

    @classmethod
    def notify(cls, channel_name: str, payload: Any = None) -> LiveEvent:
        transport = cls._transport
        if transport is not None:
            ts = int(time.time())
            new_id = transport.publish(str(channel_name), payload, ts)
            cls._wake.set()
            return LiveEvent(id=new_id, channel=str(channel_name), payload=payload, ts=ts)
        with cls._lock:
            cls._begin()
            cls._cursor = max(cls._cursor + 1, clock())
            ev = LiveEvent(id=cls._cursor, channel=str(channel_name), payload=payload, ts=int(time.time()))
            cls._events.append(ev)
            while len(cls._events) > cls.MAX_EVENTS:
                cls._known_from = cls._events.pop(0).id
        cls._deliver(ev)
        return ev

    @classmethod
    def _deliver(cls, ev: LiveEvent) -> None:
        with cls._lock:
            queues = list(cls._sse_queues)
        for q in queues:
            try:
                q.put_nowait(ev)
            except queue.Full:
                # A client that doesn't read. Its stream ends; the browser reconnects and asks for what it missed.
                cls.unregister_sse_queue(q)

    @classmethod
    def _run_pump(cls, transport: Any, after: int) -> None:
        """Hands the transport's new events to this process's streams, while there are any: one reader for all."""
        me = threading.current_thread()
        while True:
            cls._wake.clear()
            with cls._lock:
                if cls._pump is not me:
                    return
                if not cls._sse_queues:
                    cls._pump = None
                    return
            try:
                from ..db import Db

                Db.run_ended_callbacks()
                for ev in transport.since(after, None):
                    after = ev["id"]
                    cls._deliver(LiveEvent(**ev))
            except Exception as exc:
                log.warning("live events can't be read (%s): trying again", type(exc).__name__)
                time.sleep(1)
            cls._wake.wait(cls.POLL_INTERVAL)

    @classmethod
    def cursor(cls) -> int:
        if cls._transport is not None:
            return int(cls._transport.cursor())
        with cls._lock:
            cls._begin()
            return cls._cursor

    @classmethod
    def begin_page(cls) -> None:
        """The page that is rendered from here on takes its own number, when it has live values."""
        _page_start.set(None)

    @classmethod
    def page_cursor(cls) -> int:
        """The number that this page's live values begin at, taken once, before the first of them is read: a change that
        comes while the page is made is newer. A store that is down doesn't take the page with it: 0, all there is."""
        found = _page_start.get()
        if found is None:
            try:
                found = cls.cursor()
            except Exception as exc:
                log.warning("live events can't be read (%s): the page is shown, and asks for them later", type(exc).__name__)
                found = 0
            _page_start.set(found)
        return found

    @classmethod
    def channel_patterns(cls) -> list[str]:
        with cls._lock:
            return list(cls._guards.keys())

    @classmethod
    def recent_events(cls, limit: int = 50) -> list[dict[str, Any]]:
        if cls._transport is not None:
            return list(cls._transport.recent(limit))
        with cls._lock:
            return [e.to_dict() for e in reversed(cls._events[-limit:])]

    @classmethod
    def listing(cls, events: int, among: int) -> tuple[list[dict[str, Any]], list[str]]:
        """For Studio's Live Hub: the newest `events` events, on every channel, with the start of each payload's JSON
        text; and the channels of the newest `among`."""
        if cls._transport is not None:
            return cls._transport.listing(events, among)
        with cls._lock:
            newest = cls._events[: -among - 1 : -1]
        return [{**e.to_dict(), "payload": listed_text(e.payload)} for e in newest[:events]], [e.channel for e in newest]

    @classmethod
    def events_since(cls, since_id: int | str, channels: list[str], user: Any = None) -> dict[str, Any]:
        from ..db import Db

        Db.run_ended_callbacks()  # what was written in a transaction that the app began and ended on its driver
        allowed = [c for c in channels if cls.authorized(c, user=user)]
        allowed_set = set(allowed)
        since_int = int(since_id or 0)
        if cls._transport is not None:
            # The cursor first: an event that comes between the two reads is the next answer's, not lost
            cur = int(cls._transport.cursor())
            limit = 200
            events = cls._transport.since(since_int, allowed, cur, limit) if allowed and cur > since_int else []
            if len(events) >= limit:
                cur = events[-1]["id"]
            etag = hashlib.sha1(f"{cur}:{','.join(sorted(allowed))}".encode("utf-8")).hexdigest()[:16]
            return {"cursor": cur, "etag": etag, "events": events}
        with cls._lock:
            cls._begin()
            cur = cls._cursor
            if 0 < since_int < cls._known_from:
                # A page from before this process began, or that was away for long: what it missed isn't known, so each of
                # its channels has changed
                matched = [LiveEvent(id=cur, channel=c, payload=None, ts=int(time.time())) for c in sorted(allowed_set)]
            else:
                matched = [e for e in cls._events if e.id > since_int and e.channel in allowed_set]
            raw_key = f"{cur}:{','.join(sorted(allowed))}"
            etag = hashlib.sha1(raw_key.encode("utf-8")).hexdigest()[:16]
            return {
                "cursor": cur,
                "etag": etag,
                "events": [e.to_dict() for e in matched],
            }

    @classmethod
    def register_sse_queue(cls, q: queue.Queue[LiveEvent]) -> None:
        transport = cls._transport
        after = int(transport.cursor()) if transport is not None else 0
        with cls._lock:
            cls._sse_queues.append(q)
            if transport is None or cls._pump is not None or cls._transport is not transport:
                return
            cls._pump = threading.Thread(target=cls._run_pump, args=(transport, after), name="lyn-live", daemon=True)
            cls._pump.start()

    @classmethod
    def has_sse_queue(cls, q: queue.Queue[LiveEvent]) -> bool:
        with cls._lock:
            return any(x is q for x in cls._sse_queues)

    @classmethod
    def unregister_sse_queue(cls, q: queue.Queue[LiveEvent]) -> None:
        with cls._lock:
            try:
                cls._sse_queues.remove(q)
            except ValueError:
                pass

    @classmethod
    def record_read(cls, channel_name: str) -> None:
        lst = _live_reads.get()
        ch = str(channel_name)
        if lst is not None and ch not in lst:
            lst.append(ch)

    @classmethod
    def track_channels(cls, fn: Callable[[], Any]) -> tuple[Any, list[str]]:
        tracked: list[str] = []
        token = _live_reads.set(tracked)
        try:
            result = fn()
            return result, (tracked if tracked else ["default"])
        finally:
            _live_reads.reset(token)

    @classmethod
    def subscription_meta(
        cls,
        channels: str | list[str],
        *,
        rpc: str | None = None,
        args: list[Any] | None = None,
    ) -> dict[str, Any]:
        if isinstance(channels, str):
            ch_list = [channels]
        else:
            ch_list = list(dict.fromkeys(str(c) for c in channels))
        return {
            "channels": ch_list,
            "rpc": rpc,
            "args": list(args or []),
            "cursor": cls.page_cursor(),
        }

    @staticmethod
    def _invoke_guard(guard: Callable[..., Any], user: Any, ch: str) -> bool:
        try:
            params = list(inspect.signature(guard).parameters.values())
        except (TypeError, ValueError):
            params = None  # a built-in with no signature: called with the user alone
        try:
            if params is None:
                return bool(guard(user))
            positional = [
                p
                for p in params
                if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
            ]
            has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
            if has_varargs or len(positional) >= 2:
                return bool(guard(user, ch))
            if len(positional) == 1:
                return bool(guard(user))
            return bool(guard())
        except Exception as exc:
            # A guard that fails denies. Asking it again without the channel name could get another answer.
            log.warning("live channel guard for %r raised %s: access denied", ch, type(exc).__name__)
            return False


Live = LiveHub
