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
import secrets
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any, Callable

from . import _cron
from ._registered import source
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
    # What is wrong with the time or the timezone it was registered with
    mistake: str | None = None
    # The file that registered it
    source: str = ""

    def local(self, dt: datetime) -> datetime:
        return dt if self.timezone is None else dt.astimezone(self.timezone)

    def problem(self) -> str | None:
        """Why it can't be told when this task runs, or None. It never runs by itself then, and the app and the other
        tasks go on."""
        if self.mistake is not None:
            return self.mistake
        try:
            _cron.parse(self.expression)
        except ValueError as exc:
            return str(exc)
        return None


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
        any process that shares this one's Cache store (a folder, Redis).

        An expression that can't be read doesn't stop the app: that task never runs, and says so in the log each time the
        scheduler looks, in `lynpy schedule:list` and in Lyn Studio."""
        mistake = zone = None
        try:
            zone = _zone(timezone)
        except ValueError as exc:
            mistake = str(exc)
        task = ScheduledTask(str(name), str(expression), lambda: None, zone, bool(without_overlapping), int(lock_minutes), mistake)

        def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
            cls._tasks.append(replace(task, fn=func, source=source()))
            return func

        return decorator if fn is None else decorator(fn)

    @classmethod
    def _at(cls, name: str, hhmm: object, end: str, fn: Callable[..., Any] | None, opts: dict[str, Any]) -> Any:
        """cron() at a time of the day; `end`: the other fields."""
        try:
            hour, minute = _cron.time_of_day(hhmm)
        except ValueError as exc:
            told = str(exc)

            def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
                cls.cron(name, str(hhmm), func, **opts)
                cls._tasks[-1].mistake = told
                return func

            return decorator if fn is None else decorator(fn)
        return cls.cron(name, f"{minute} {hour} {end}", fn, **opts)

    @classmethod
    def every_minute(cls, name: str, fn: Callable[..., Any] | None = None, **opts: Any) -> Any:
        return cls.cron(name, "* * * * *", fn, **opts)

    @classmethod
    def every_five_minutes(cls, name: str, fn: Callable[..., Any] | None = None, **opts: Any) -> Any:
        return cls.cron(name, "*/5 * * * *", fn, **opts)

    @classmethod
    def hourly(cls, name: str, fn: Callable[..., Any] | None = None, *, minute: int = 0, **opts: Any) -> Any:
        return cls.cron(name, f"{minute} * * * *", fn, **opts)

    @classmethod
    def daily_at(cls, name: str, hhmm: str = "00:00", fn: Callable[..., Any] | None = None, **opts: Any) -> Any:
        return cls._at(name, hhmm, "* * *", fn, opts)

    @classmethod
    def weekly(
        cls, name: str, *, day: int = 0, hhmm: str = "00:00", fn: Callable[..., Any] | None = None, **opts: Any
    ) -> Any:
        """`day`: 0 is Sunday (7 too), 1 Monday."""
        return cls._at(name, hhmm, f"* * {day}", fn, opts)

    @classmethod
    def job(cls, name: str, expression: str, job: str, payload: Any = None, *, priority: int = 0, **opts: Any) -> None:
        """Dispatches a queue job when due: `lynpy queue:work` runs it, with its retries."""
        from .queue import Queue

        cls.cron(name, expression, lambda: Queue.dispatch(job, payload, priority=priority), **opts)

    @classmethod
    def next_runs(cls, task: ScheduledTask, count: int = 1, after: datetime | None = None) -> list[datetime]:
        """When a task runs next, looking at most eight years ahead (29 February). A ValueError when that can't be told."""
        if (problem := task.problem()) is not None:
            raise ValueError(problem)
        start = (after or datetime.now()).astimezone(task.timezone)
        at = start.replace(second=0, microsecond=0).timestamp()
        zone = task.timezone
        out: list[datetime] = []
        cron = _cron.parse(task.expression)
        for day in range(8 * 366):
            # A day none of whose minutes can match is passed over at once (two days before and after too: the
            # zone's clocks, and Samoa left out a whole day)
            noon = start + timedelta(days=day)
            if not any(cron.day(noon + timedelta(days=d)) for d in range(-2, 3)):
                at += 86400
                continue
            # Where the clocks don't change, the times of a day are counted up: asking the system for each is slow on
            # macOS in a process that was forked, as a server's workers are
            plain = cls._offset_at(zone, at - _DST_WINDOW) == cls._offset_at(zone, at + 86400)
            first = datetime.fromtimestamp(at + 60, zone)
            for minute in range(1440):
                at += 60
                when = first + timedelta(minutes=minute) if plain else datetime.fromtimestamp(at, zone)
                if cron.minute(when) if plain else cls._due(cron, when):
                    out.append(when)
                    if len(out) >= count:
                        return out
        return out

    # Minutes that passed while a task or the computer took its time, whose tasks work() still runs
    CATCH_UP = 60

    @classmethod
    def work(cls, *, stop: Callable[[], bool] = lambda: False, sleep: Callable[[float], Any] = time.sleep) -> None:
        """Runs the due tasks every minute until `stop()` is true: `lynpy schedule:work`. A task that was due while
        another one ran for longer than a minute runs after it, once however often it was due."""
        last = -1
        while not stop():
            now = time.time()
            minute = int(now // 60)
            if minute != last:
                passed = minute - last - 1 if 0 <= last < minute else 0
                last = minute
                if passed:
                    cls._catch_up(now, passed)
                else:
                    cls.run_due(datetime.fromtimestamp(now))
            sleep(min(1.0, 60 - time.time() % 60))

    @classmethod
    def _catch_up(cls, now: float, passed: int) -> None:
        looked = min(passed, cls.CATCH_UP)
        log.warning(
            "the scheduler is %d minute(s) late: tasks that were due run now%s", passed,
            f", those of the first {passed - looked} minute(s) are left out" if looked < passed else "",
        )  # fmt: skip
        cls._tell_problems()
        seen: list[ScheduledTask] = []
        for ago in range(looked, -1, -1):
            cls.run_due(datetime.fromtimestamp((now // 60 - ago) * 60 if ago else now), without=seen)

    @classmethod
    def matches(cls, expression: str, dt: datetime | None = None) -> bool:
        """Whether an expression names this minute. (One that can't be read names none.)"""
        try:
            cron = _cron.parse(str(expression))
        except ValueError:
            return False
        return cls._due(cron, dt or datetime.now())

    @classmethod
    def _due(cls, cron: _cron.Cron, now: datetime) -> bool:
        if cron.minute(now):
            # The second pass through a repeated hour: a fixed-time entry already ran in the first one
            return not (cron.fixed_time and cls._in_repeated_hour(now))
        return cron.fixed_time and cls._matches_skipped_time(cron, now)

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
    def _matches_skipped_time(cls, cron: _cron.Cron, dt: datetime) -> bool:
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
            if cron.minute(datetime.fromtimestamp(wall, timezone.utc)):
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
        """(Without those of which it can't be told: see ScheduledTask.problem.)"""
        now = dt or datetime.now()
        return [t for t in cls._tasks if t.mistake is None and cls.matches(t.expression, t.local(now))]

    @classmethod
    def _tell_problems(cls) -> None:
        for task in cls._tasks:
            if (problem := task.problem()) is not None:
                log.error("the scheduled task %s doesn't run: %s", task.name, problem)

    @classmethod
    def run_due(cls, dt: datetime | None = None, *, without: list[ScheduledTask] | None = None) -> list[str]:
        """Runs the due tasks and returns the names of those that worked. One that raises, or whose time can't be read, is
        logged, and the others still run. `without`: tasks to leave out, to which those that ran are added."""
        now = dt or datetime.now()
        if without is None:
            cls._tell_problems()
        done = []
        for task in cls.due_tasks(now):
            if without is not None:
                if any(task is t for t in without):
                    continue
                without.append(task)
            if cls.run_task(task, now)["status"] == "ran":
                done.append(task.name)
        return done

    @classmethod
    def run_task(
        cls,
        task: ScheduledTask,
        now: datetime,
        *,
        locked: Callable[[str, str], Any] | None = None,
        release: Callable[[], Any] | None = None,
    ) -> dict[str, Any]:
        """Runs a task, due or not, unless the lock of `without_overlapping` is taken: `{"status": "ran", "failed" or
        "skipped", "durationMs", "error"}`. `locked` is called with the lock's name and this run's mark in it, once it is
        this run's. `release` gives back what the caller holds for the run. Both are given back before the run shows as
        ended: who sees that may start the next one."""
        from .cache import Cache
        from .db import Db

        lock, mark = cls.lock_name(task) if task.without_overlapping else None, secrets.token_hex(12)
        try:
            if lock is not None and not Cache.add(lock, mark, ttl=task.lock_minutes * 60):
                return {"status": "skipped", "durationMs": None, "error": None}
        except Exception as exc:  # (Redis is down: the tasks without a lock still run)
            log.exception("the scheduled task %s wasn't run: its lock can't be taken", task.name)
            return {"status": "failed", "durationMs": None, "error": str(exc)}

        def free() -> None:
            nonlocal lock, release
            held, lock = lock, None  # (once)
            give, release = release, None
            try:
                if held is not None:
                    Cache.forget_if(held, mark)
            except Exception:
                log.exception("the lock of the scheduled task %s can't be given back: it ends by itself", task.name)
            finally:
                if give is not None:
                    give()

        kept = run = None
        try:
            if lock is not None and locked is not None:
                locked(lock, mark)
            kept = ActivityStore.keeping()  # Studio's list, in development
            keys = [] if kept is None else kept.task_keys(cls._tasks)
            at = next((i for i, t in enumerate(cls._tasks) if t is task), None)
            run = None if kept is None or at is None else kept.run_started(keys[at])
            started = time.perf_counter()
            status, error = "ran", None
            try:
                with Db.nothing_left_open(f"the scheduled task {task.name}"):
                    task.fn(task.local(now)) if _takes_time(task.fn) else task.fn()
            except Exception as exc:
                log.exception("the scheduled task %s failed", task.name)
                status, error = "failed", exc
            ms = round((time.perf_counter() - started) * 1000, 2)
            free()
            if kept is not None:
                ended, run = run, None
                kept.run_ended(ended, status, ms, error, keys)
            return {"status": status, "durationMs": ms, "error": None if error is None else str(error)}
        finally:
            if kept is not None:
                kept.run_lost(run)  # sys.exit() in the task: this process may well end now
            free()

    @staticmethod
    def lock_name(task: ScheduledTask) -> str:
        return f"lyn:schedule:{task.name}"

    @classmethod
    def reset(cls) -> None:
        cls._tasks = []
