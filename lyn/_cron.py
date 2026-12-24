"""Reads cron expressions: `minute hour day month weekday`, each `*`, a number, a range, a list of them, with steps.

As Vixie cron: `7` is Sunday too, a step counts from the start of its range (`*/2` as day is 1, 3, 5...), and when both the
day and the weekday are given (neither starts with `*`), a day that matches either one counts: `0 0 1 * 1` is the 1st and
every Monday.
"""

from __future__ import annotations

import re
from datetime import datetime
from functools import lru_cache

ALIASES = {
    "@yearly": "0 0 1 1 *",
    "@annually": "0 0 1 1 *",
    "@monthly": "0 0 1 * *",
    "@weekly": "0 0 * * 0",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@hourly": "0 * * * *",
    "@every_minute": "* * * * *",
}
_FIELDS = (("minute", 0, 59), ("hour", 0, 23), ("day", 1, 31), ("month", 1, 12), ("weekday", 0, 7))
_PART_RE = re.compile(r"(?:\*|([0-9]{1,4})(?:-([0-9]{1,4}))?)(?:/([0-9]{1,4}))?")
_TIME_RE = re.compile(r"([01]?[0-9]|2[0-3]):([0-5][0-9])")


class Cron:
    """The minutes an expression stands for."""

    def __init__(self, expression: str) -> None:
        text = expression.strip()
        fields = ALIASES.get(text.lower(), text).split()
        if len(fields) != 5:
            raise ValueError(f"{expression!r} isn't a cron expression of five fields: minute hour day month weekday")
        try:
            sets = [_values(field, *about) for field, about in zip(fields, _FIELDS)]
        except ValueError as exc:
            raise ValueError(f"{expression!r} isn't a cron expression: {exc}") from None
        self.minutes, self.hours, self.days, self.months, weekdays = sets
        self.weekdays = frozenset(day % 7 for day in weekdays)
        self.any_day = fields[2].startswith("*") or fields[4].startswith("*")
        # Minute and hour are both given: such a time of the day runs once also when the clocks change
        self.fixed_time = not fields[0].startswith("*") and not fields[1].startswith("*")

    def day(self, wall: datetime) -> bool:
        if wall.month not in self.months:
            return False
        day, weekday = wall.day in self.days, wall.isoweekday() % 7 in self.weekdays
        return day and weekday if self.any_day else day or weekday

    def minute(self, wall: datetime) -> bool:
        return wall.minute in self.minutes and wall.hour in self.hours and self.day(wall)


def _values(field: str, label: str, low: int, high: int) -> frozenset[int]:
    out: set[int] = set()
    for part in field.split(","):
        m = _PART_RE.fullmatch(part)
        if m is None:
            raise ValueError(f"{part!r} can't be read as {label} (*, */n, n, a-b, a-b/n, a,b)")
        first, last, step = (None if n is None else int(n) for n in m.groups())
        start = low if first is None else first
        # (`5/10` is from 5 on, as cron has it)
        end = last if last is not None else high if first is None or step is not None else start
        if step == 0:
            raise ValueError(f"a step of 0 in {part!r}")
        if not low <= start <= end <= high:
            raise ValueError(f"{part!r} is out of range for {label} ({low}-{high})")
        out.update(range(start, end + 1, step or 1))
    return frozenset(out)


@lru_cache(maxsize=512)
def parse(expression: str) -> Cron:
    """The expression, read; a ValueError says what is wrong with it."""
    return Cron(expression)


def time_of_day(text: object) -> tuple[int, int]:
    """Hour and minute of `08:30`."""
    m = _TIME_RE.fullmatch(str(text).strip())
    if m is None:
        raise ValueError(f"{str(text)!r} isn't a time of the day (HH:MM, 00:00 to 23:59)")
    return int(m[1]), int(m[2])
