"""Zero-dependency 5-field Cron Task Scheduler (`lynpy schedule:run`).

Expressions are read as wall-clock time in the timezone of the datetime they are checked against: a naive
datetime (`datetime.now()`, the default) is the system's local time, an aware one its own zone
(`datetime.now(ZoneInfo("America/New_York"))`).

Daylight-saving changes follow Vixie cron, and only affect fixed-time entries (minute and hour both not starting
with `*`). When clocks go back, the repeated hour doesn't run them a second time. When clocks go forward, entries
whose time fell in the skipped hour run in the first minute after the change. Entries whose minute or hour starts
with `*` (every few minutes, hourly) keep following the real clock, so they run in both copies of a repeated hour
and not at all in a skipped one.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable

# Vixie cron looks for a clock change in the 3 hours before the minute it checks
_DST_WINDOW = 3 * 3600


@dataclass
class ScheduledTask:
    name: str
    expression: str
    fn: Callable[..., Any]


class Schedule:
    _tasks: list[ScheduledTask] = []

    @classmethod
    def tasks(cls) -> list[ScheduledTask]:
        return cls._tasks

    @classmethod
    def cron(cls, name: str, expression: str, fn: Callable[..., Any] | None = None) -> Any:
        if fn is not None:
            cls._tasks.append(ScheduledTask(name=str(name), expression=str(expression), fn=fn))
            return fn

        def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
            cls._tasks.append(ScheduledTask(name=str(name), expression=str(expression), fn=func))
            return func

        return decorator

    @classmethod
    def every_minute(cls, name: str, fn: Callable[..., Any] | None = None) -> Any:
        return cls.cron(name, "* * * * *", fn)

    @classmethod
    def every_five_minutes(cls, name: str, fn: Callable[..., Any] | None = None) -> Any:
        return cls.cron(name, "*/5 * * * *", fn)

    @classmethod
    def hourly(cls, name: str, fn: Callable[..., Any] | None = None, *, minute: int = 0) -> Any:
        return cls.cron(name, f"{int(minute)} * * * *", fn)

    @classmethod
    def daily_at(cls, name: str, hhmm: str = "00:00", fn: Callable[..., Any] | None = None) -> Any:
        h, m = (int(x) for x in str(hhmm).split(":", 1))
        return cls.cron(name, f"{m} {h} * * *", fn)

    @classmethod
    def weekly(cls, name: str, *, day: int = 0, hhmm: str = "00:00", fn: Callable[..., Any] | None = None) -> Any:
        h, m = (int(x) for x in str(hhmm).split(":", 1))
        return cls.cron(name, f"{m} {h} * * {int(day)}", fn)

    @classmethod
    def matches(cls, expression: str, dt: datetime | None = None) -> bool:
        now = dt or datetime.now()
        fields = str(expression).strip().split()
        if len(fields) != 5:
            return False
        if cls._matches_wall_clock(fields, now):
            # The second pass through a repeated hour: a fixed-time entry already ran in the first one
            return not (cls._fixed_time(fields) and cls._in_repeated_hour(now))
        return cls._fixed_time(fields) and cls._matches_skipped_time(fields, now)

    @classmethod
    def _matches_wall_clock(cls, fields: list[str], wall: datetime) -> bool:
        # Standard cron weekday: Sunday=0, Monday=1 .. Saturday=6
        cron_wday = (wall.weekday() + 1) % 7
        values = (wall.minute, wall.hour, wall.day, wall.month, cron_wday)
        return all(cls._field_matches(expr, val) for expr, val in zip(fields, values))

    @staticmethod
    def _fixed_time(fields: list[str]) -> bool:
        return not fields[0].startswith("*") and not fields[1].startswith("*")

    @classmethod
    def _in_repeated_hour(cls, dt: datetime) -> bool:
        """The clocks went back within the last 3 hours and `dt` is in the stretch they repeat, i.e. the same
        wall-clock time already happened once with the earlier offset."""
        ts = dt.timestamp()
        change = cls._offset_change_before(dt)
        if change is None:
            return False
        at, delta, _before = change
        return delta < 0 and at <= ts < at - delta

    @classmethod
    def _matches_skipped_time(cls, fields: list[str], dt: datetime) -> bool:
        """In the first minute after the clocks went forward, True if the entry's time fell in the wall-clock
        minutes that were skipped, so it runs late rather than not at all that day."""
        ts = dt.timestamp()
        change = cls._offset_change_before(dt)
        if change is None:
            return False
        at, delta, before = change
        if delta <= 0 or ts < at or ts >= at + 60:
            return False
        # The skipped wall-clock minutes, read as the UTC fields of (instant + old offset)
        for wall in range(at + before, at + before + delta, 60):
            if cls._matches_wall_clock(fields, datetime.fromtimestamp(wall, timezone.utc)):
                return True
        return False

    @staticmethod
    def _offset_change_before(dt: datetime) -> tuple[int, int, int] | None:
        """The UTC-offset change of `dt`'s timezone in the 3 hours up to `dt`, as (first instant with the new
        offset, change in seconds, offset before), or None.

        Offsets at instants are compared rather than read from a list of transitions, which some tz databases
        don't carry for future years. A naive `dt` is local time, so the system zone's offsets are used.
        """
        tz = dt.tzinfo

        def offset_at(t: int) -> int:
            if tz is None:
                return int(time.localtime(t).tm_gmtoff)
            off = datetime.fromtimestamp(t, tz).utcoffset()
            return int(off.total_seconds()) if off is not None else 0

        ts = math.floor(dt.timestamp())
        lo = ts - _DST_WINDOW
        before = offset_at(lo)
        after = offset_at(ts)
        if before == after:
            return None  # fixed-offset zones and zones with no change in the window
        # The first second with the new offset: lo has the old one, hi the new one
        hi = ts
        while hi - lo > 1:
            mid = (lo + hi) // 2
            if offset_at(mid) == before:
                lo = mid
            else:
                hi = mid
        return hi, after - before, before

    @classmethod
    def due_tasks(cls, dt: datetime | None = None) -> list[ScheduledTask]:
        now = dt or datetime.now()
        return [t for t in cls._tasks if cls.matches(t.expression, now)]

    @classmethod
    def run_due(cls, dt: datetime | None = None) -> list[str]:
        now = dt or datetime.now()
        ran: list[str] = []
        for t in cls.due_tasks(now):
            try:
                t.fn(now)
            except TypeError:
                t.fn()
            ran.append(t.name)
        return ran

    @classmethod
    def reset(cls) -> None:
        cls._tasks = []

    @staticmethod
    def _field_matches(expr: str, value: int) -> bool:
        for part in expr.split(","):
            if part == "*":
                return True
            if part.startswith("*/"):
                step = int(part[2:])
                if step > 0 and value % step == 0:
                    return True
            elif "-" in part:
                a_s, b_s = part.split("-", 1)
                if int(a_s) <= value <= int(b_s):
                    return True
            else:
                if int(part) == value:
                    return True
        return False
