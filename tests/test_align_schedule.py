"""The scheduler: a failing task, overlapping runs, timezones, queue jobs, the loop."""

from __future__ import annotations

import os
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from typing import Any
from unittest.mock import patch
from zoneinfo import ZoneInfo

from lyn import Cache, Db, Queue, Schedule, _cron, schedule
from lyn.schedule import ScheduledTask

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
        self.assertEqual(at("0 0 29 2 *"), ["2028-02-29 00:00"])
        self.assertEqual([d.strftime("%Y") for d in Schedule.next_runs(Schedule.tasks()[0], 1, datetime(2097, 1, 1, tzinfo=timezone.utc))], ["2104"])  # (2100 has none)
        self.assertEqual(at("0 9 1 * 1", 3), ["2026-12-21 09:00", "2026-12-28 09:00", "2027-01-01 09:00"])

    def test_next_runs_where_the_clocks_change(self) -> None:
        """The same minutes as those the scheduler finds due when it looks at every one of them."""
        for name, before in (("America/New_York", datetime(2026, 3, 7, 23, 10)), ("America/New_York", datetime(2026, 10, 31, 23, 10)), ("Australia/Lord_Howe", datetime(2026, 4, 4, 1, 40)), ("America/New_York", datetime(2026, 11, 1, 0, 20)),
                             ("Asia/Tokyo", datetime(2026, 3, 7)), ("Australia/Lord_Howe", datetime(2026, 10, 3, 23, 0, 17)), ("America/Santiago", datetime(2026, 9, 5, 22)), ("Pacific/Apia", datetime(2011, 12, 29, 22))):  # fmt: skip
            zone = ZoneInfo(name)
            start = before.replace(tzinfo=zone)
            for expression in ("30 2 * * *", "30 1 * * *", "*/20 * * * *", "0 2 * * 0", "45 1,3 * * *", "0 0 * * *", "15 */2 * * *", "10-20/5 1,2 * * *"):
                with self.subTest(name, start=before, expression=expression):
                    Schedule.reset()
                    Schedule.cron("t", expression, lambda: None, timezone=name)
                    every = (datetime.fromtimestamp((start.timestamp() // 60 + n) * 60, zone) for n in range(1, 2 * 1440))
                    due = [d.isoformat() for d in every if Schedule.matches(expression, d)]
                    self.assertEqual([d.isoformat() for d in Schedule.next_runs(Schedule.tasks()[0], len(due), start)], due)

    def test_a_date_after_a_day_that_never_was(self) -> None:
        """Samoa left out the 30th of December 2011: what was due then runs in the first minute after it."""
        Schedule.cron("t", "0 12 30 12 *", lambda: None, timezone="Pacific/Apia")
        after = datetime(2011, 12, 29, 22, tzinfo=ZoneInfo("Pacific/Apia"))
        self.assertEqual([f"{d:%Y-%m-%d %H:%M}" for d in Schedule.next_runs(Schedule.tasks()[0], 2, after)], ["2011-12-31 00:00", "2012-12-30 12:00"])

    def test_an_expression_that_can_t_be_read_stops_neither_the_app_nor_the_others(self) -> None:
        run = lambda: self.ran.append("bad")  # noqa: E731
        bad = {
            "of five fields": lambda: Schedule.cron("few", "every day", run),
            "'61' is out of range for minute": lambda: Schedule.cron("minute", "61 * * * *")(run),
            "'25:00' isn't a time": lambda: Schedule.daily_at("hour", "25:00", run),
            "'noon' isn't a time": lambda: Schedule.weekly("word", day=1, hhmm="noon")(run),
            "'08:60' isn't a time": lambda: Schedule.daily_at("sixty", "08:60", run, without_overlapping=True),
            "'75' is out of range": lambda: Schedule.hourly("hourly", run, minute=75),
            "'9' is out of range for weekday": lambda: Schedule.weekly("day", day=9, fn=run),
            "Unknown timezone 'Mars/Base'": lambda: Schedule.every_minute("zone", run, timezone="Mars/Base"),
        }
        for register in bad.values():
            register()
        Schedule.every_minute("good", lambda: self.ran.append("good"))
        for told, task in zip(bad, Schedule.tasks()):
            with self.subTest(task.name):
                self.assertIn(told, str(task.problem()))
                with self.assertRaisesRegex(ValueError, "isn't|Unknown"):
                    Schedule.next_runs(task)
        self.assertEqual((Schedule.tasks()[0].expression, Schedule.tasks()[2].expression, Schedule.tasks()[-1].problem()), ("every day", "25:00", None))
        with self.assertLogs("lyn", "ERROR") as logged:
            self.assertEqual(Schedule.run_due(NOON), ["good"])
        self.assertEqual((len(logged.output), self.ran), (len(bad), ["good"]))
        self.assertFalse(Schedule.matches("every day", NOON))

    def test_what_expressions_mean(self) -> None:
        def days(expression: str, month: int = 12) -> list[int]:
            return [d for d in range(1, 32) if Schedule.matches(expression, datetime(2026, month, d, 0, 0))]

        def minutes(expression: str) -> list[int]:
            return [m for m in range(60) if Schedule.matches(expression, datetime(2026, 12, 18, 0, m))]

        sundays, mondays = [6, 13, 20, 27], [7, 14, 21, 28]
        self.assertEqual((days("0 0 * * 0"), days("0 0 * * 7")), (sundays, sundays))
        self.assertEqual(days("0 0 * * 5-7"), sorted([*sundays, 4, 11, 18, 25, 5, 12, 19, 26]))
        self.assertEqual(days("0 0 1 * 1"), [1, *mondays])  # either one
        self.assertEqual(days("0 0 */2 * 1"), [7, 21])  # (a day that starts with * has to match too)
        self.assertEqual(days("0 0 */10 * *"), [1, 11, 21, 31])  # a step counts from the first day
        self.assertEqual(days("0 0 1 */6 *", 1) + days("0 0 1 */6 *", 7) + days("0 0 1 */6 *", 8), [1, 1])
        self.assertEqual(minutes("0-59/20 * * * *"), [0, 20, 40])
        self.assertEqual((minutes("1-5/2 0 * * *"), minutes("50/4 * * * *"), minutes("1,3-4,58-59 * * * *")), ([1, 3, 5], [50, 54, 58], [1, 3, 4, 58, 59]))
        for alias, same in (("@daily", "0 0 * * *"), ("@HOURLY", "0 * * * *"), ("@weekly", "0 0 * * 0"), ("@monthly", "0 0 1 * *"), ("@yearly", "0 0 1 1 *")):
            self.assertEqual((days(alias), minutes(alias)), (days(same), minutes(same)), alias)
        for bad in ("* * * *", "x * * * *", "* * * * * *", "*/a * * * *", "1-2-3 * * * *", "1-x * * * *", "*/0 * * * *", "60 * * * *", "* 24 * * *", "* * 0 * *", "* * * 13 *",
                    "* * * * 8", "10-5 * * * *", "1, * * * *", "-1 * * * *", "+1 * * * *", "1/2/3 * * * *", "* * * * mon", "\u0661 * * * *", "@reboot", ""):  # fmt: skip
            with self.subTest(bad), self.assertRaisesRegex(ValueError, "isn't a cron expression"):
                _cron.parse(bad)

    def test_the_loop_runs_each_minute_once(self) -> None:
        turns = iter([False, False, False, True])
        Schedule.every_minute("tick", lambda: self.ran.append("tick"))
        Schedule.work(stop=lambda: next(turns), sleep=lambda s: self.assertTrue(0 < s <= 1))
        self.assertIn(len(self.ran), (1, 2))  # (2 when a minute began meanwhile)

    def test_what_was_due_while_another_task_ran_runs_after_it(self) -> None:
        start = int(NOON.timestamp())
        clock = [float(start)]

        def slow() -> None:
            self.ran.append("slow")
            clock[0] += 200 if len(self.ran) == 1 else 0

        Schedule.cron("slow", "0 12 * * *", slow)
        Schedule.cron("at two", "2 12 * * *", lambda now: self.ran.append(("at two", now.minute)))
        Schedule.every_minute("tick", lambda now: self.ran.append(("tick", now.minute)))
        Schedule.cron("at five", "5 12 * * *", lambda: self.ran.append("at five"))
        turns = iter([False, False, False, True])
        with patch.object(schedule.time, "time", lambda: clock[0]), self.assertLogs("lyn", "WARNING") as logged:
            Schedule.work(stop=lambda: next(turns), sleep=lambda s: None)
        self.assertEqual(self.ran[0], "slow")
        self.assertEqual(self.ran[2:], [("tick", 1), ("at two", 2)])  # each once
        self.assertIn("2 minute(s) late", logged.output[0])
        # Longer than an hour: only the last hour's
        self.ran.clear()
        clock[0] = float(start)
        Schedule.tasks()[:] = [ScheduledTask("lost", "1 12 * * *", lambda: self.ran.append("lost")), ScheduledTask("kept", "50 13 * * *", lambda: self.ran.append("kept"))]
        turns = iter([False, False, True])
        with patch.object(schedule.time, "time", lambda: clock[0]), self.assertLogs("lyn", "WARNING") as logged:
            Schedule.work(stop=lambda: next(turns), sleep=lambda s: clock.__setitem__(0, start + 7200.0))
        self.assertEqual((self.ran, "59 minute(s) are left out" in logged.output[0]), (["kept"], True), logged.output)

    def test_a_transaction_that_a_task_leaves_open_doesn_t_reach_the_next(self) -> None:
        self.addCleanup(Db.reset)
        Db.connect(":memory:").execute("CREATE TABLE notes (body TEXT)")

        def left_open() -> None:
            Db.connection().execute("BEGIN")
            Db.table("notes").insert({"body": "left open"})
            raise KeyError

        Schedule.every_minute("left open", left_open)
        Schedule.every_minute("next", lambda: Db.table("notes").insert({"body": "next"}))
        with self.assertLogs("lyn", "ERROR") as logged:
            self.assertEqual(Schedule.run_due(NOON), ["next"])
        self.assertIn("left open left a transaction open", "".join(logged.output))
        Db.connection()._ensure_sqlite().rollback()
        self.assertEqual(Db.table("notes").pluck("body"), ["next"])
        # One that was open before stays: it is the caller's
        Db.connection().execute("BEGIN")
        with self.assertLogs("lyn", "ERROR"):
            Schedule.run_due(NOON)
        self.assertTrue(Db.in_transaction())
        Db.connection().execute("ROLLBACK")

    def test_the_same_for_a_job(self) -> None:
        self.addCleanup(Db.reset)
        self.addCleanup(Queue.reset)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = os.path.join(folder.name, "app.sqlite3")
        Db.connect(path).execute("CREATE TABLE notes (body TEXT)")
        Queue.use_database()
        Queue.define("open", lambda payload, job: (Db.connection().execute("BEGIN"), Db.table("notes").insert({"body": "x"})) and None)
        first, second = Queue.dispatch("open"), Queue.dispatch("open")
        with self.assertLogs("lyn.db", "ERROR"):
            self.assertEqual([job["status"] for job in Queue.work_all()], ["completed"] * 2)
        other = Db.connect(path, name="other")
        self.assertEqual({r["id"]: r["status"] for r in other.query("SELECT id, status FROM _lyn_jobs")}, {first: "completed", second: "completed"})
        self.assertEqual(other.table("notes").count(), 0)

    def test_another_thread_s_transaction_goes_on(self) -> None:
        self.addCleanup(Db.reset)
        conn = Db.connect(":memory:")
        conn.execute("CREATE TABLE notes (body TEXT)")
        inside, done = threading.Event(), threading.Event()

        def other() -> None:
            with conn.transaction():
                conn.table("notes").insert({"body": "kept"})
                inside.set()
                done.wait(10)

        thread = threading.Thread(target=other)

        def task() -> None:
            thread.start()
            inside.wait(10)

        Schedule.every_minute("task", task)
        self.assertEqual(Schedule.run_due(NOON), ["task"])
        done.set()
        thread.join(10)
        self.assertEqual(conn.table("notes").count(), 1)


class TaskLockTest(EmptySchedule):
    def test_the_lock_is_kept_as_long_as_it_says(self) -> None:
        asked: list[Any] = []

        class Store:
            def add(self, key: str, value: Any, ttl: Any = None) -> bool:
                asked.append((key, ttl))
                self.value = value
                return True

            def get(self, key: str) -> Any:
                return self.value

            def forget(self, key: str) -> None:
                asked.append(key)

        Cache.use(Store())  # type: ignore[arg-type]
        Schedule.cron("plain", "* * * * *", lambda: None)
        Schedule.cron("locked", "* * * * *", lambda: None, without_overlapping=True, lock_minutes=7)
        for task in Schedule.tasks():
            Schedule.run_task(task, NOON, locked=lambda name, mark: asked.append((name, len(mark))))
        self.assertEqual(asked, [("lyn:schedule:locked", 420), ("lyn:schedule:locked", 24), "lyn:schedule:locked"])

    def test_a_run_gives_back_only_its_own_lock(self) -> None:
        """One that took longer than its lock lasts: another run has it by then."""
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        for store in (Cache.MemoryStore(), Cache.FileStore(folder.name)):
            Cache.use(store)
            Schedule.reset()

            def slow() -> None:
                Cache.put("lyn:schedule:slow", "another run's")

            Schedule.every_minute("slow", slow, without_overlapping=True)
            Schedule.run_due(NOON)
            self.assertEqual(Cache.get("lyn:schedule:slow"), "another run's")
            self.assertEqual((Cache.forget_if("lyn:schedule:slow", "mine"), Cache.forget_if("lyn:schedule:slow", "another run's"), Cache.get("lyn:schedule:slow")), (False, True, None))
            Cache.put("ended", 1, ttl=0.01)
            time.sleep(0.02)
            self.assertEqual((Cache.forget_if("ended", 1), Cache.forget_if("never", None)), (False, False))
        Cache.use(type("Own", (), {"get": lambda _s, k: 1, "forget": lambda _s, k: True})())
        self.assertEqual((Cache.forget_if("x", 1), Cache.forget_if("x", 2)), (True, False))

    def test_a_cache_that_fails_at_the_end_doesn_t_stop_the_scheduler(self) -> None:
        class Store(Cache.MemoryStore):
            def forget_if(self, key: str, value: Any) -> bool:
                raise ConnectionError("Redis is down")

        Cache.use(Store())
        Schedule.every_minute("first", lambda: self.ran.append(1), without_overlapping=True)
        Schedule.every_minute("second", lambda: self.ran.append(2))
        with self.assertLogs("lyn", "ERROR") as logged:
            self.assertEqual(Schedule.run_due(NOON), ["first", "second"])
        self.assertIn("can't be given back", logged.output[0])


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
            ("* 1 * * *", datetime(2027, 11, 7, 1, 30, fold=1), True), ("30 * * * *", datetime(2027, 11, 7, 1, 30, fold=1), True),
            ("*/30 2 * * *", datetime(2027, 3, 14, 3, 0), False),
        ):  # fmt: skip
            self.assertEqual(Schedule.matches(expression, at), due, f"{expression} {at!r}")

    def test_the_minute_it_is_now(self) -> None:
        self.assertTrue(Schedule.matches("* * * * *"))
        self.assertFalse(Schedule.matches(f"* * * {datetime.now().month % 12 + 1} *"))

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
