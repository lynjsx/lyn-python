"""Regressions for bugs that show only on some Python versions or setups (ported from Lyn PHP's CI fixes).

- Live table notifications wait for COMMIT, in every kind of open transaction.
- Cron entries across daylight-saving changes (America/New_York, 2026).
- reset() hooks clear process-wide state, so one suite never sees another's.
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import unittest
from datetime import datetime, timedelta, timezone
from typing import Any

from lyn import Auth, Db, Live, Schedule

try:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
except ImportError:  # pragma: no cover - Python 3.9+ has zoneinfo
    ZoneInfo = None  # type: ignore[assignment,misc]
    ZoneInfoNotFoundError = Exception  # type: ignore[assignment,misc]


class Order(Db.Model):
    table_name = "orders"
    live_channel = "orders"
    fillable = ("item",)


def _order_events() -> list[dict[str, Any]]:
    return [e for e in Live.recent_events(100) if e["channel"] == "orders"]


class TransactionNotificationTest(unittest.TestCase):
    """A watched-table write inside a transaction publishes nothing until COMMIT, and nothing after ROLLBACK."""

    def setUp(self) -> None:
        Db.reset()
        Live.reset()
        self.conn = Db.connect(":memory:")
        self.conn.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY AUTOINCREMENT, item TEXT)")

    def tearDown(self) -> None:
        Db.reset()
        Live.reset()

    def test_outside_a_transaction_publishes_at_once(self) -> None:
        self.assertFalse(Db.in_transaction())
        Order.create({"item": "a"})
        self.assertEqual(len(_order_events()), 1)

    def test_transaction_publishes_once_after_commit(self) -> None:
        with self.conn.transaction(immediate=True):
            # Lyn's own BEGIN IMMEDIATE counts, whatever the driver's flag says
            self.assertTrue(self.conn.in_transaction())
            self.assertTrue(Db.in_transaction())
            self.assertEqual(self.conn.transaction_level(), 1)
            Order.create({"item": "a"})
            self.assertEqual(_order_events(), [], "nothing before COMMIT")
        self.assertFalse(self.conn.in_transaction())
        self.assertEqual(len(_order_events()), 1, "once after COMMIT")
        self.assertEqual(_order_events()[0]["payload"]["action"], "create")

    def test_transaction_rollback_publishes_nothing(self) -> None:
        with self.assertRaises(RuntimeError):
            with self.conn.transaction():
                Order.create({"item": "a"})
                raise RuntimeError("abort")
        self.assertEqual(_order_events(), [])
        self.assertEqual(self.conn.table("orders").count(), 0)

    def test_nested_transactions_are_savepoints(self) -> None:
        with self.conn.transaction():
            Order.create({"item": "outer"})
            with self.conn.transaction():
                self.assertEqual(self.conn.transaction_level(), 2)
                Order.create({"item": "kept"})
            with self.assertRaises(ValueError):
                with self.conn.transaction():
                    Order.create({"item": "dropped"})
                    raise ValueError("inner abort")
            self.assertEqual(_order_events(), [], "the released savepoint waits for the outer COMMIT")
        self.assertEqual(sorted(r["item"] for r in self.conn.table("orders").get()), ["kept", "outer"])
        self.assertEqual(len(_order_events()), 2, "outer + released savepoint; the rolled-back one never")

        # A rolled-back outer transaction drops the released savepoint's notifications too
        Live.reset()
        with self.assertRaises(RuntimeError):
            with self.conn.transaction():
                with self.conn.transaction():
                    Order.create({"item": "gone"})
                raise RuntimeError("abort")
        self.assertEqual(_order_events(), [])

    def test_transaction_begun_directly_on_the_connection(self) -> None:
        self.conn.execute("BEGIN")
        self.assertTrue(self.conn.in_transaction())
        self.assertTrue(Db.in_transaction())
        Order.create({"item": "a"})
        self.assertEqual(_order_events(), [], "nothing while the raw transaction is open")
        # transaction() inside it is a savepoint, not a second BEGIN
        with self.conn.transaction():
            Order.create({"item": "b"})
        self.assertEqual(_order_events(), [])
        self.conn.execute("COMMIT")
        self.assertFalse(self.conn.in_transaction())
        self.assertEqual(len(_order_events()), 2)
        self.assertEqual(self.conn.table("orders").count(), 2)

        Live.reset()
        self.conn.execute("BEGIN")
        Order.create({"item": "c"})
        self.conn.execute("ROLLBACK")
        self.assertEqual(_order_events(), [])
        self.assertEqual(self.conn.table("orders").count(), 2)

    def test_native_dbapi_connection(self) -> None:
        raw = sqlite3.connect(":memory:", check_same_thread=False)
        try:
            raw.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY AUTOINCREMENT, item TEXT)")
            raw.commit()
            conn = Db.connect(native=raw)
            with conn.transaction():
                with conn.transaction():
                    Order.create({"item": "a"})
                self.assertTrue(conn.in_transaction())
                self.assertEqual(_order_events(), [])
            self.assertEqual(len(_order_events()), 1)

            Live.reset()
            with self.assertRaises(RuntimeError):
                with conn.transaction():
                    Order.create({"item": "b"})
                    raise RuntimeError("abort")
            self.assertEqual(_order_events(), [])
            self.assertEqual(raw.execute("SELECT COUNT(*) FROM orders").fetchone()[0], 1)
        finally:
            Db.reset()
            raw.close()

    def test_failing_after_commit_callback_does_not_stop_the_others(self) -> None:
        ran: list[str] = []

        def boom() -> None:
            raise RuntimeError("callback failed")

        with self.assertLogs("lyn.db", level="ERROR"):
            with self.conn.transaction():
                self.conn.after_commit(boom)
                self.conn.after_commit(lambda: ran.append("second"))
        self.assertEqual(ran, ["second"])


@unittest.skipIf(ZoneInfo is None, "zoneinfo not available")
class CronDaylightSavingTest(unittest.TestCase):
    """America/New_York, 2026: Vixie cron's rules for the repeated and the skipped hour."""

    def setUp(self) -> None:
        Schedule.reset()
        try:
            self.ny = ZoneInfo("America/New_York")
        except ZoneInfoNotFoundError:  # Windows without the tzdata package
            self.skipTest("no tz database: pip install tzdata")

    def tearDown(self) -> None:
        Schedule.reset()

    def runs(self, expression: str, start_utc: datetime, minutes: int) -> list[str]:
        out: list[str] = []
        for i in range(minutes):
            at = (start_utc + timedelta(minutes=i)).astimezone(self.ny)
            if Schedule.matches(expression, at):
                out.append(at.strftime("%H:%M %Z"))
        return out

    def test_fall_back(self) -> None:
        # 2026-11-01: 01:00-01:59 happens twice in New York
        start = datetime(2026, 11, 1, 4, 0, tzinfo=timezone.utc)
        self.assertEqual(self.runs("30 1 * * *", start, 240), ["01:30 EDT"], "a 01:30 job runs once")
        self.assertEqual(
            self.runs("0 * * * *", start, 240),
            ["00:00 EDT", "01:00 EDT", "01:00 EST", "02:00 EST"],
            "an hourly job runs every real hour",
        )

    def test_spring_forward(self) -> None:
        # 2026-03-08: 02:00-02:59 doesn't exist in New York
        start = datetime(2026, 3, 8, 5, 0, tzinfo=timezone.utc)
        self.assertEqual(self.runs("30 2 * * *", start, 240), ["03:00 EDT"], "a 02:30 job runs at 03:00")
        self.assertEqual(self.runs("15 3 * * *", start, 240), ["03:15 EDT"], "a job after the gap is unaffected")

    def test_run_due_uses_the_same_rules(self) -> None:
        ran: list[str] = []
        Schedule.daily_at("dst", "01:30", lambda: ran.append("dst"))
        first = datetime(2026, 11, 1, 5, 30, tzinfo=timezone.utc).astimezone(self.ny)
        repeated = datetime(2026, 11, 1, 6, 30, tzinfo=timezone.utc).astimezone(self.ny)
        self.assertEqual((first.strftime("%H:%M"), repeated.strftime("%H:%M")), ("01:30", "01:30"))
        self.assertEqual(Schedule.run_due(first), ["dst"], "first 01:30")
        self.assertEqual(Schedule.run_due(repeated), [], "repeated 01:30")

    @unittest.skipIf(sys.platform == "win32", "TZ environment variable not honoured")
    def test_naive_local_time_as_schedule_run_uses_it(self) -> None:
        # `lynpy schedule:run` checks datetime.now(): naive, in the system zone. Run in a child with TZ set
        script = (
            "import time\n"
            "from datetime import datetime, timezone\n"
            "from lyn import Schedule\n"
            "if time.localtime(1783000000).tm_gmtoff == time.localtime(1767000000).tm_gmtoff:\n"
            "    print('NO-TZDATA'); raise SystemExit\n"
            "def runs(expr, start):\n"
            "    t0 = start.timestamp()\n"
            "    return [datetime.fromtimestamp(t0 + 60 * i).strftime('%H:%M') for i in range(240)\n"
            "            if Schedule.matches(expr, datetime.fromtimestamp(t0 + 60 * i))]\n"
            "print(runs('30 1 * * *', datetime(2026, 11, 1, 4, 0, tzinfo=timezone.utc)),\n"
            "      runs('30 2 * * *', datetime(2026, 3, 8, 5, 0, tzinfo=timezone.utc)))\n"
        )
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        env = dict(os.environ, TZ="America/New_York", PYTHONPATH=root)
        out = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, env=env, cwd=root, check=True)
        if out.stdout.strip() == "NO-TZDATA":
            self.skipTest("the C library has no America/New_York zone")
        self.assertEqual(out.stdout.strip(), "['01:30'] ['03:00']")

    def test_fixed_offset_and_utc_have_no_changes(self) -> None:
        for tz in (timezone.utc, timezone(timedelta(hours=2))):
            at = datetime(2026, 3, 8, 2, 30, tzinfo=tz)
            self.assertTrue(Schedule.matches("30 2 * * *", at))
            self.assertFalse(Schedule.matches("30 2 * * *", at + timedelta(minutes=30)))


class ResetHooksTest(unittest.TestCase):
    def test_auth_reset_forgets_the_configured_secret(self) -> None:
        Auth.reset()
        default = Auth.secret()
        Auth.set_secret("suite-a-secret-that-is-long-enough-123")
        self.assertEqual(Auth.secret(), "suite-a-secret-that-is-long-enough-123")
        Auth.reset()
        self.assertNotEqual(Auth.secret(), "suite-a-secret-that-is-long-enough-123")
        self.assertEqual(Auth.secret(), default)

    def test_db_reset_drops_pending_transaction_callbacks(self) -> None:
        Db.reset()
        Live.reset()
        conn = Db.connect(":memory:")
        conn.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY AUTOINCREMENT, item TEXT)")
        conn.execute("BEGIN")
        Order.create({"item": "a"})
        Db.reset()  # the connection closes; its open transaction is rolled back
        self.assertEqual(_order_events(), [])
        Live.reset()


if __name__ == "__main__":
    unittest.main()
