"""Zero-dependency 5-field Cron Task Scheduler (`lynpy schedule:run`)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable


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
        # Standard cron weekday: Sunday=0, Monday=1 .. Saturday=6
        cron_wday = (now.weekday() + 1) % 7
        values = (now.minute, now.hour, now.day, now.month, cron_wday)
        return all(cls._field_matches(expr, val) for expr, val in zip(fields, values))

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
