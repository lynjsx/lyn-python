"""Zero-dependency 5-field Cron Task Scheduler (`lynpy schedule:work`, or `lynpy schedule:run` every minute from cron).

Expressions are read as wall-clock time in the task's `timezone`, else in that of the datetime they are checked
against: a naive datetime (`datetime.now()`, the default) is the system's local time, an aware one its own zone
(`datetime.now(ZoneInfo("America/New_York"))`).

Daylight-saving changes follow Vixie cron, and only affect fixed-time entries (minute and hour both not starting
with `*`). When clocks go back, the repeated hour doesn't run them a second time. When clocks go forward, entries
whose time fell in the skipped hour run in the first minute after the change. Entries whose minute or hour starts
with `*` (every few minutes, hourly) keep following the real clock, so they run in both copies of a repeated hour
and not at all in a skipped one.
"""

from __future__ import annotations

import inspect
import logging
import math
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any, Callable

from .activity_store import ActivityStore

log = logging.getLogger("lyn")

# Vixie cron looks for a clock change in the 3 hours before the minute it checks
_DST_WINDOW = 3 * 3600


@dataclass
class ScheduledTask:
    name: str
    expression: str
    fn: Callable[..., Any]
    timezone: tzinfo | None = None
    # Skip a run while the one before it goes on, in any process that shares this one's Cache store
    without_overlapping: bool = False
    # When a run's lock ends by itself: its process died
    lock_minutes: int = 1440

    def local(self, dt: datetime) -> datetime:
        return dt if self.timezone is None else dt.astimezone(self.timezone)


def _zone(value: str | tzinfo | None) -> tzinfo | None:
    if value is None or isinstance(value, tzinfo):
        return value
    from zoneinfo import ZoneInfo

    try:
        return ZoneInfo(str(value))
    except Exception as exc:
        raise ValueError(f"Unknown timezone {value!r} (on Windows, zone names need `pip install tzdata`)") from exc


def _takes_time(fn: Callable[..., Any]) -> bool:
    """Whether a task wants the time it runs for: `lambda now: ...`, not `lambda: ...`."""
    try:
        inspect.signature(fn).bind(None)
        return True
    except TypeError:
        return False
    except ValueError:  # a built-in that doesn't tell
        return True


class Schedule:
    _tasks: list[ScheduledTask] = []

    @classmethod
    def tasks(cls) -> list[ScheduledTask]:
        return cls._tasks

    @classmethod
    def cron(
        cls,
        name: str,
        expression: str,
        fn: Callable[..., Any] | None = None,
        *,
        timezone: str | tzinfo | None = None,
        without_overlapping: bool = False,
        lock_minutes: int = 1440,
    ) -> Any:
        """`timezone`: "Asia/Tokyo" or a tzinfo. `without_overlapping`: skip a run while the one before it goes on, in
        any process that shares this one's Cache store (a folder, Redis)."""
        cls._check(str(name), str(expression))
        zone = _zone(timezone)

        def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
            cls._tasks.append(
                ScheduledTask(str(name), str(expression), func, zone, bool(without_overlapping), int(lock_minutes))
            )
            return func

        return decorator if fn is None else decorator(fn)

    @classmethod
    def _check(cls, name: str, expression: str) -> None:
        fields = expression.split()
        try:
            if len(fields) != 5:
                raise ValueError
            for field in fields:
                cls._field_matches(field, -1)
        except ValueError:
            raise ValueError(f"{name}: {expression!r} isn't a cron expression of five fields (*, */n, n, a-b, a,b)") from None

    @classmethod
    def every_minute(cls, name: str, fn: Callable[..., Any] | None = None, **opts: Any) -> Any:
        return cls.cron(name, "* * * * *", fn, **opts)

    @classmethod
    def every_five_minutes(cls, name: str, fn: Callable[..., Any] | None = None, **opts: Any) -> Any:
        return cls.cron(name, "*/5 * * * *", fn, **opts)

    @classmethod
    def hourly(cls, name: str, fn: Callable[..., Any] | None = None, *, minute: int = 0, **opts: Any) -> Any:
        return cls.cron(name, f"{int(minute)} * * * *", fn, **opts)

    @classmethod
    def daily_at(cls, name: str, hhmm: str = "00:00", fn: Callable[..., Any] | None = None, **opts: Any) -> Any:
        h, m = (int(x) for x in str(hhmm).split(":", 1))
        return cls.cron(name, f"{m} {h} * * *", fn, **opts)

    @classmethod
    def weekly(
        cls, name: str, *, day: int = 0, hhmm: str = "00:00", fn: Callable[..., Any] | None = None, **opts: Any
    ) -> Any:
        h, m = (int(x) for x in str(hhmm).split(":", 1))
        return cls.cron(name, f"{m} {h} * * {int(day)}", fn, **opts)

    @classmethod
    def job(cls, name: str, expression: str, job: str, payload: Any = None, *, priority: int = 0, **opts: Any) -> None:
        """Dispatches a queue job when due: `lynpy queue:work` runs it, with its retries."""
        from .queue import Queue

        cls.cron(name, expression, lambda: Queue.dispatch(job, payload, priority=priority), **opts)

    @classmethod
    def next_runs(cls, task: ScheduledTask, count: int = 1, after: datetime | None = None) -> list[datetime]:
        """When a task runs next, looking at most four years ahead (29 February)."""
        start = (after or datetime.now()).astimezone(task.timezone)
        at = start.replace(second=0, microsecond=0).timestamp()
        zone = task.timezone
        out: list[datetime] = []
        fields = task.expression.split()
        if not all(any(cls._field_matches(expr, v) for v in range(n)) for expr, n in zip(fields, (60, 24))):
            return out  # minute 75: never
        for day in range(4 * 366):
            # A day none of whose minutes can match is passed over at once (the day before and after too: the zone)
            noon = start + timedelta(days=day)
            if not any(cls._day_matches(fields, noon + timedelta(days=d)) for d in (-1, 0, 1)):
                at += 86400
                continue
            # Where the clocks don't change, the times of a day are counted up: asking the system for each is slow on
            # macOS in a process that was forked, as a server's workers are
            plain = cls._offset_at(zone, at - _DST_WINDOW) == cls._offset_at(zone, at + 86400)
            first = datetime.fromtimestamp(at + 60, zone)
            for minute in range(1440):
                at += 60
                when = first + timedelta(minutes=minute) if plain else datetime.fromtimestamp(at, zone)
                if cls._matches_wall_clock(fields, when) if plain else cls.matches(task.expression, when):
                    out.append(when)
                    if len(out) >= count:
                        return out
        return out

    @classmethod
    def _day_matches(cls, fields: list[str], day: datetime) -> bool:
        values = (day.day, day.month, (day.weekday() + 1) % 7)
        return all(cls._field_matches(expr, val) for expr, val in zip(fields[2:], values))

    @classmethod
    def work(cls, *, stop: Callable[[], bool] = lambda: False, sleep: Callable[[float], Any] = time.sleep) -> None:
        """Runs the due tasks every minute until `stop()` is true: `lynpy schedule:work`."""
        last = -1
        while not stop():
            now = time.time()
            if int(now // 60) != last:
                last = int(now // 60)
                cls.run_due()
            sleep(min(1.0, 60 - time.time() % 60))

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
    def _offset_at(tz: tzinfo | None, t: float) -> int:
        """The seconds a timezone (None: the system's) is ahead of UTC at an instant."""
        if tz is None:
            return int(time.localtime(t).tm_gmtoff)
        off = datetime.fromtimestamp(t, tz).utcoffset()
        return int(off.total_seconds()) if off is not None else 0

    @staticmethod
    def _offset_change_before(dt: datetime) -> tuple[int, int, int] | None:
        """The UTC-offset change of `dt`'s timezone in the 3 hours up to `dt`, as (first instant with the new
        offset, change in seconds, offset before), or None.

        Offsets at instants are compared rather than read from a list of transitions, which some tz databases
        don't carry for future years. A naive `dt` is local time, so the system zone's offsets are used.
        """

        def offset_at(t: int) -> int:
            return Schedule._offset_at(dt.tzinfo, t)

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
        return [t for t in cls._tasks if cls.matches(t.expression, t.local(now))]

    @classmethod
    def run_due(cls, dt: datetime | None = None) -> list[str]:
        """Runs the due tasks and returns the names of those that worked. One that raises is logged, and the others
        still run."""
        now = dt or datetime.now()
        return [t.name for t in cls.due_tasks(now) if cls.run_task(t, now)["status"] == "ran"]

    @classmethod
    def run_task(cls, task: ScheduledTask, now: datetime, *, locked: Callable[[], Any] | None = None) -> dict[str, Any]:
        """Runs a task, due or not, unless the lock of `without_overlapping` is taken: `{"status": "ran", "failed" or
        "skipped", "durationMs", "error"}`. `locked` is called once that lock is this run's."""
        from .cache import Cache

        lock = cls.lock_name(task) if task.without_overlapping else None
        try:
            if lock is not None and not Cache.add(lock, 1, ttl=task.lock_minutes * 60):
                return {"status": "skipped", "durationMs": None, "error": None}
        except Exception as exc:  # (Redis is down: the tasks without a lock still run)
            log.exception("the scheduled task %s wasn't run: its lock can't be taken", task.name)
            return {"status": "failed", "durationMs": None, "error": str(exc)}
        kept = run = None
        try:
            if lock is not None and locked is not None:
                locked()
            kept = ActivityStore.keeping()  # Studio's list, in development
            keys = [] if kept is None else kept.task_keys(cls._tasks)
            at = next((i for i, t in enumerate(cls._tasks) if t is task), None)
            run = None if kept is None or at is None else kept.run_started(keys[at])
            started = time.perf_counter()
            status, error = "ran", None
            try:
                task.fn(task.local(now)) if _takes_time(task.fn) else task.fn()
            except Exception as exc:
                log.exception("the scheduled task %s failed", task.name)
                status, error = "failed", exc
            ms = round((time.perf_counter() - started) * 1000, 2)
            if kept is not None:
                kept.run_ended(run, status, ms, error, keys)
                run = None
            return {"status": status, "durationMs": ms, "error": None if error is None else str(error)}
        finally:
            if kept is not None:
                kept.run_lost(run)  # sys.exit() in the task: this process may well end now
            if lock is not None:
                Cache.forget(lock)

    @staticmethod
    def lock_name(task: ScheduledTask) -> str:
        return f"lyn:schedule:{task.name}"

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
