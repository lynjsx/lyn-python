"""Realtime `live()` subscription hub supporting:
- Deny-by-default channel authorization (`LiveHub.channel("orders", guard)`)
- Automatic table/model channel tracking during SSR (`LiveHub.track_channels(...)`)
- Monotonic cursor log + ETag 304 for fast multiplexed polling
- Native Server-Sent Events (SSE) stream (`GET /_lyn/live?stream=1`)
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

log = logging.getLogger("lyn")

_live_reads: ContextVar[list[str] | None] = ContextVar("lyn_live_reads", default=None)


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
    _cursor: int = 0
    _sse_queues: list[queue.Queue[LiveEvent]] = []

    @classmethod
    def reset(cls) -> None:
        with cls._lock:
            cls._guards = {}
            cls._events = []
            cls._cursor = 0
            cls._sse_queues = []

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
    def notify(cls, channel_name: str, payload: Any = None) -> LiveEvent:
        with cls._lock:
            cls._cursor += 1
            ev = LiveEvent(id=cls._cursor, channel=str(channel_name), payload=payload, ts=int(time.time()))
            cls._events.append(ev)
            while len(cls._events) > cls.MAX_EVENTS:
                cls._events.pop(0)
            queues = list(cls._sse_queues)
        for q in queues:
            try:
                q.put_nowait(ev)
            except queue.Full:
                # A client that doesn't read. Its stream ends; the browser reconnects and asks for what it missed.
                cls.unregister_sse_queue(q)
        return ev

    @classmethod
    def cursor(cls) -> int:
        with cls._lock:
            return cls._cursor

    @classmethod
    def channel_patterns(cls) -> list[str]:
        with cls._lock:
            return list(cls._guards.keys())

    @classmethod
    def recent_events(cls, limit: int = 50) -> list[dict[str, Any]]:
        with cls._lock:
            return [e.to_dict() for e in reversed(cls._events[-limit:])]

    @classmethod
    def events_since(cls, since_id: int | str, channels: list[str], user: Any = None) -> dict[str, Any]:
        allowed = [c for c in channels if cls.authorized(c, user=user)]
        allowed_set = set(allowed)
        since_int = int(since_id or 0)
        with cls._lock:
            cur = cls._cursor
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
        with cls._lock:
            cls._sse_queues.append(q)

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
            "cursor": cls.cursor(),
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
