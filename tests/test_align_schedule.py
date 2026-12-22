"""The scheduler: a failing task, overlapping runs, timezones, queue jobs, the loop."""

from __future__ import annotations

import os
import time
import unittest
from datetime import datetime, timezone
from typing import Any
from unittest.mock import patch
from zoneinfo import ZoneInfo

from lyn import Cache, Queue, Schedule, schedule

NOON = datetime(2026, 12, 18, 12, 0)


class EmptySchedule(unittest.TestCase):
    def setUp(self) -> None:
        Schedule.reset()
        Queue.reset()
        Cache.reset()
        self.ran: list[Any] = []

    def tearDown(self) -> None:
        EmptySchedule.setUp(self)


class ScheduleTest(EmptySchedule):
    def test_a_task_that_fails_does_not_stop_the_others(self) -> None:
        def boom() -> None:
            self.ran.append("boom")
            raise TypeError("inside the task")

        Schedule.every_minute("boom", boom)
        Schedule.every_minute("fine", lambda now: self.ran.append(now))
        with self.assertLogs("lyn", "ERROR"):
            self.assertEqual(Schedule.run_due(NOON), ["fine"])
        self.assertEqual(self.ran, ["boom", NOON])  # each once, whatever its error

    def test_a_run_is_skipped_while_the_one_before_it_goes_on(self) -> None:
        def slow() -> None:
            self.ran.append(Schedule.run_due(NOON))  # the next minute's run, meanwhile

        Schedule.every_minute("slow", slow, without_overlapping=True)
        self.assertEqual(Schedule.run_due(NOON), ["slow"])
        self.assertEqual(Schedule.run_due(NOON), ["slow"])
        self.assertEqual(self.ran, [[], []])

    def test_a_task_in_its_own_timezone(self) -> None:
        Schedule.daily_at("tokyo", "09:00", lambda now: self.ran.append(now.hour), timezone=timezone.utc)
        Schedule.cron("named", "0 9 * * *", lambda: None, timezone="Asia/Tokyo")
        self.assertEqual(Schedule.run_due(datetime(2026, 12, 18, 9, 0, tzinfo=timezone.utc)), ["tokyo"])
        self.assertEqual(Schedule.run_due(datetime(2026, 12, 18, 0, 0, tzinfo=timezone.utc)), ["named"])
        self.assertEqual(self.ran, [9])
        with self.assertRaisesRegex(ValueError, "Unknown timezone"):
            Schedule.every_minute("x", lambda: None, timezone="Mars/Base")

    def test_a_task_can_be_a_queue_job(self) -> None:
        Queue.define("digest", lambda payload, job: payload["n"])
        Schedule.job("nightly", "0 12 * * *", "digest", {"n": 3})
        self.assertEqual(Schedule.run_due(NOON), ["nightly"])
        self.assertEqual(Queue.work_next()["result"], 3)

    def test_next_runs(self) -> None:
        def at(expression: str, count: int = 1) -> list[str]:
            Schedule.reset()
            Schedule.cron("t", expression, lambda: None, timezone=timezone.utc)
            after = datetime(2026, 12, 18, 12, 0, 30, tzinfo=timezone.utc)
            return [d.strftime("%Y-%m-%d %H:%M") for d in Schedule.next_runs(Schedule.tasks()[0], count, after)]

        self.assertEqual(at("*/30 * * * *", 2), ["2026-12-18 12:30", "2026-12-18 13:00"])
        self.assertEqual(at("0 12 * * *"), ["2026-12-19 12:00"])
        self.assertEqual(at("15 3 1 6 *"), ["2027-06-01 03:15"])
        self.assertEqual(at("0 0 31 2 *"), [])

    def test_next_runs_where_the_clocks_change(self) -> None:
        """The same minutes as those the scheduler finds due when it looks at every one of them."""
        for name, before in (("America/New_York", datetime(2026, 3, 7, 23, 10)), ("America/New_York", datetime(2026, 10, 31, 23, 10)), ("Australia/Lord_Howe", datetime(2026, 4, 4, 1, 40)), ("America/New_York", datetime(2026, 11, 1, 0, 20)),
                             ("Asia/Tokyo", datetime(2026, 3, 7))):  # fmt: skip
            zone = ZoneInfo(name)
            start = before.replace(tzinfo=zone)
            for expression in ("30 2 * * *", "30 1 * * *", "*/20 * * * *", "0 2 * * 0", "45 1,3 * * *"):
                with self.subTest(name, start=before, expression=expression):
                    Schedule.reset()
                    Schedule.cron("t", expression, lambda: None, timezone=name)
                    every = (datetime.fromtimestamp(start.timestamp() + 60 * n, zone) for n in range(1, 2 * 1440))
                    due = [d.isoformat() for d in every if Schedule.matches(expression, d)]
                    self.assertEqual([d.isoformat() for d in Schedule.next_runs(Schedule.tasks()[0], len(due), start)], due)

    def test_a_wrong_expression_is_refused_at_once(self) -> None:
        for bad in ("* * * *", "x * * * *", "* * * * * *", "*/a * * * *"):
            with self.assertRaisesRegex(ValueError, "cron expression"):
                Schedule.cron("bad", bad, lambda: None)

    def test_the_loop_runs_each_minute_once(self) -> None:
        turns = iter([False, False, False, True])
        Schedule.every_minute("tick", lambda: self.ran.append("tick"))
        Schedule.work(stop=lambda: next(turns), sleep=lambda s: self.assertTrue(0 < s <= 1))
        self.assertIn(len(self.ran), (1, 2))  # (2 when a minute began meanwhile)


class TaskLockTest(EmptySchedule):
    def test_the_lock_is_kept_as_long_as_it_says(self) -> None:
        asked: list[Any] = []

        class Store:
            def add(self, key: str, value: Any, ttl: Any = None) -> bool:
                asked.append((key, ttl))
                return True

            def forget(self, key: str) -> None:
                asked.append(key)

        Cache.use(Store())  # type: ignore[arg-type]
        Schedule.cron("plain", "* * * * *", lambda: None)
        Schedule.cron("locked", "* * * * *", lambda: None, without_overlapping=True, lock_minutes=7)
        for task in Schedule.tasks():
            Schedule.run_task(task, NOON, locked=lambda name=task.name: asked.append(name))
        self.assertEqual(asked, [("lyn:schedule:locked", 420), "locked", "lyn:schedule:locked"])


@unittest.skipUnless(hasattr(time, "tzset"), "the system's zone can't be changed here")
class SystemZoneTest(EmptySchedule):
    """Times without a zone are the system's, whose clocks change too."""

    def setUp(self) -> None:
        super().setUp()
        before = os.environ.get("TZ")

        def back() -> None:
            os.environ.pop("TZ", None)
            if before is not None:
                os.environ["TZ"] = before
            time.tzset()

        self.addCleanup(back)
        os.environ["TZ"] = "EST5EDT,M3.2.0,M11.1.0"  # New York's rule, which needs no list of zones
        time.tzset()

    def test_when_clocks_change(self) -> None:
        for expression, at, due in (
            ("30 2 * * *", datetime(2027, 3, 14, 3, 0), True), ("30 2 * * *", datetime(2027, 3, 14, 3, 1), False), ("30 2 * * *", datetime(2027, 3, 15, 3, 0), False),
            ("30 1 * * *", datetime(2027, 11, 7, 1, 30), True), ("30 1 * * *", datetime(2027, 11, 7, 1, 30, fold=1), False), ("*/30 * * * *", datetime(2027, 11, 7, 1, 30, fold=1), True),
        ):  # fmt: skip
            self.assertEqual(Schedule.matches(expression, at), due, f"{expression} {at!r}")

    def test_the_next_runs(self) -> None:
        Schedule.cron("x", "30 2 * * *", lambda: None)
        runs = Schedule.next_runs(Schedule.tasks()[0], count=3, after=datetime(2027, 3, 13, 0, 0))
        self.assertEqual([f"{r:%d %H:%M}" for r in runs], ["13 02:30", "14 03:00", "15 02:30"])


class TaskArgumentTest(unittest.TestCase):
    def test_a_built_in_that_does_not_tell_its_arguments_gets_the_time(self) -> None:
        def unknown(*args: object) -> object:
            raise ValueError("no signature found")

        with patch("lyn.schedule.inspect.signature", unknown):
            self.assertTrue(schedule._takes_time(print))
        self.assertEqual((schedule._takes_time(lambda now: 1), schedule._takes_time(lambda: 1)), (True, False))


if __name__ == "__main__":
    unittest.main()
