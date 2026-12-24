"""Live events shared by the processes of an app, through a table and through Redis.

LYN_TEST_REDIS="host:port" runs the Redis tests against that server too (its keys start with lyntest:).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from typing import Any

from devtools_base import together

from lyn import Cache, Db, Live, LiveHub
from lyn.http.app import App
from lyn.http.request import Request
from lyn.project import Project

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class FakeRedis:
    """What RedisTransport asks of a server, kept in this process."""

    prefix = "t:"

    def __init__(self) -> None:
        self.number = 0
        self.events: list[tuple[int, str]] = []
        self.lock = threading.Lock()

    def command(self, *parts: str) -> Any:
        with self.lock:
            name = parts[0]
            if name == "EVAL":
                self.number = max(self.number + 1, int(parts[7]))
                self.events = [*self.events, (self.number, f"{self.number} {parts[5]}")][-int(parts[6]):]
                return self.number
            if name == "GET":
                return str(self.number) if self.number else None
            if name == "ZRANGEBYSCORE":
                end = float("inf") if parts[3] == "+inf" else int(parts[3])
                return [text for n, text in self.events if int(parts[2][1:]) < n <= end]
            if name == "ZREVRANGE":
                return [text for _, text in reversed(self.events)][: int(parts[3]) + 1]
            raise AssertionError(parts)


class SharedEvents:
    def use(self) -> None:
        raise NotImplementedError

    def begin_again(self) -> None:
        """The server starts again, with nothing left of the events it had."""
        Live.reset()
        self.use()
        Live.channel("news")

    def test_the_numbers_go_on_after_a_restart(self) -> None:
        for i in range(5):
            Live.notify("news", i)
        old = Live.cursor()
        time.sleep(0.01)
        self.begin_again()
        event = Live.notify("news", "new")
        self.assertGreater(event.id, old)
        answer = Live.events_since(old, ["news"])
        self.assertGreater(answer["cursor"], old)
        self.assertEqual(answer["events"][-1]["id"], event.id)

    def test_many_at_the_same_moment_have_a_number_each(self) -> None:
        found = together(*[lambda: [Live.notify("news", i).id for i in range(20)]] * 5)
        self.assertEqual(len({n for part in found for n in part}), 100)

    def setUp(self) -> None:
        Db.reset()
        Live.reset()
        self.root = tempfile.mkdtemp(prefix="lyn_live_")
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.use()
        Live.channel("news")
        self.start = Live.cursor()

    def tearDown(self) -> None:
        reader = Live._pump
        Live.reset()
        if reader is not None:  # (it would open the database once more, and make its folder again)
            Live._wake.set()
            reader.join(10)
        Db.reset()

    def test_events_have_growing_numbers_and_are_read_once(self) -> None:
        first = Live.notify("news", {"title": "é 😀", "n": [1]})
        Live.notify("secret", 1)
        answer = Live.events_since(self.start, ["news", "secret"])
        self.assertEqual([(e["id"], e["channel"], e["payload"]) for e in answer["events"]],
                         [(first.id, "news", {"title": "é 😀", "n": [1]})])
        self.assertEqual(answer["cursor"], Live.cursor())
        again = Live.events_since(answer["cursor"], ["news"])
        self.assertEqual((again["events"], again["cursor"]), ([], answer["cursor"]))
        self.assertEqual([e["channel"] for e in Live.recent_events(1)], ["secret"])
        # A page that is ahead (the events were cleared since) starts again from the server's number
        self.assertEqual(Live.events_since(self.start + 999, ["news"])["cursor"], Live.cursor())

    def test_many_events_come_in_parts(self) -> None:
        for i in range(250):
            Live.notify("news", i)
        first = Live.events_since(self.start, ["news"])
        rest = Live.events_since(first["cursor"], ["news"])
        self.assertEqual([e["payload"] for e in first["events"] + rest["events"]], list(range(250)))

    def test_a_stream_gets_events_of_before_and_after_it_opened(self) -> None:
        os.makedirs(os.path.join(self.root, "ui", "pages"))
        app = App(Project(self.root))
        Live.notify("news", "before")
        req = Request.build(method="GET", path=f"/_lyn/live?channels=news&stream=1&timeout=10&since={self.start}")
        chunks = app.handle(req).iter_bytes()
        seen: list[Any] = []
        sent = False
        for chunk in chunks:
            if chunk.startswith(b"id:"):
                seen.append(json.loads(chunk.split(b"data: ", 1)[1])["payload"])
            if not sent:
                sent = True
                for text in ("after", "last"):
                    Live.notify("news", text)
            if seen[-1:] == ["last"]:
                break
        chunks.close()
        self.assertEqual(seen, ["before", "after", "last"])


class DatabaseEventsTest(SharedEvents, unittest.TestCase):
    def use(self) -> None:
        Db.connect(os.path.join(self.root, "app.sqlite3"), wal=True)
        Live.use_database()

    def begin_again(self) -> None:
        Db.reset()
        os.unlink(os.path.join(self.root, "app.sqlite3"))
        super().begin_again()

    def test_another_process_updates_this_ones_pages(self) -> None:
        Db.connection().execute("CREATE TABLE news (id INTEGER PRIMARY KEY, title TEXT)")
        code = (
            "import sys\nfrom lyn import Db, Live\nDb.connect(sys.argv[1])\nLive.use_database()\nLive.channel('news')\n"
            "Db.table('news').insert({'title': 'from a job'})\nLive.notify('news', {'pid': 1})\n"
        )
        env = {**os.environ, "PYTHONPATH": REPO, "PYTHONDONTWRITEBYTECODE": "1"}
        subprocess.run([sys.executable, "-c", code, os.path.join(self.root, "app.sqlite3")], check=True, env=env, timeout=30)
        self.assertEqual([e["payload"] for e in Live.events_since(self.start, ["news"])["events"]], [None, {"pid": 1}])

    def test_an_event_waits_for_the_commit(self) -> None:
        with Db.transaction():
            self.assertEqual(Live.notify("news", "in").id, 0)
            self.assertEqual(Live.events_since(self.start, ["news"])["events"], [])
        with self.assertRaises(KeyError):
            with Db.transaction():
                Live.notify("news", "undone")
                raise KeyError
        self.assertEqual([e["payload"] for e in Live.events_since(self.start, ["news"])["events"]], ["in"])

    def test_a_transaction_of_thousands_of_writes(self) -> None:
        """After its first 1,000 events only the last of each channel is told."""
        for name in ("news", "rare", "late"):
            Live.channel(name)
        with Db.transaction():
            Live.notify("rare", "once")
            for i in range(3000):
                Live.notify("news", i)
            Live.notify("late", "end")
        rows = [(r["channel"], json.loads(r["payload"])) for r in Db.connection().query("SELECT channel, payload FROM _lyn_live_events ORDER BY id")]
        self.assertEqual(rows, [("rare", "once"), *(("news", i) for i in [*range(999), 2999]), ("late", "end")])
        done: list[int] = []
        with Db.transaction():
            for i in range(1500):
                Db.connection().after_commit(lambda i=i: done.append(i))
        self.assertEqual(len(done), 1500, "an app's own callbacks all run")

    def test_old_events_are_removed(self) -> None:
        Live.use_database(retention=100)
        Live.notify("news", "old")
        Db.table("_lyn_live_events").update({"created_at": int(time.time()) - 200})
        Live.use_database(retention=100)
        Live.notify("news", "new")
        self.assertEqual([e["payload"] for e in Live.recent_events()], ["new"])

    def test_the_events_table_is_not_a_page_s_data(self) -> None:
        Live.channel("*")
        Live.notify("news", 1)  # (its own insert must not publish an event again)
        self.assertEqual(len(Live.recent_events()), 1)
        self.assertEqual(Live.track_channels(Live.cursor)[1], ["default"])


class RedisEventsTest(SharedEvents, unittest.TestCase):
    def use(self) -> None:
        Live.use_redis(FakeRedis())

    def test_only_the_last_events_are_kept(self) -> None:
        for i in range(1005):
            Live.notify("news", i)
        self.assertEqual(len(Live.recent_events(5000)), 1000)


@unittest.skipUnless(os.environ.get("LYN_TEST_REDIS"), "LYN_TEST_REDIS isn't set")
class RedisServerTest(RedisEventsTest):
    def use(self) -> None:
        host, _, port = os.environ["LYN_TEST_REDIS"].partition(":")
        store = Cache.RedisStore(host=host, port=int(port or 6379), prefix="lyntest:")
        store.command("DEL", "lyntest:live:cursor", "lyntest:live:events")
        self.addCleanup(store.command, "DEL", "lyntest:live:cursor", "lyntest:live:events")
        Live.use_redis(store)


class TwoDatabasesTest(unittest.TestCase):
    """The events are kept in one database, and the app writes in another."""

    def setUp(self) -> None:
        Db.reset()
        Live.reset()
        self.addCleanup(Db.reset)
        self.addCleanup(Live.reset)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for name in ("default", "second"):
            conn = Db.connect(os.path.join(tmp.name, name + ".sqlite3"), name=name)
            conn.execute("CREATE TABLE news (id INTEGER PRIMARY KEY, title TEXT)")
        Live.channel("news")

    def writes(self, events_in: str, write_in: str) -> None:
        Live.use_database(events_in)
        news, events = Db.connection(write_in), Db.connection(events_in)
        start = Live.cursor()

        def heard(count: int, why: str) -> None:
            nonlocal start
            answer = Live.events_since(start, ["news"])
            self.assertEqual(len(answer["events"]), count, why)
            start = answer["cursor"]

        news.table("news").insert({"title": "a"})
        heard(1, "a write")
        with news.transaction():
            news.table("news").insert({"title": "b"})
            heard(0, "not committed yet")
        heard(1, "a transaction")
        with self.assertRaises(KeyError), news.transaction():
            news.table("news").insert({"title": "c"})
            raise KeyError
        heard(0, "rolled back")
        # The events' connection has a transaction of its own open, and takes it back: what was written elsewhere stays
        with self.assertRaises(KeyError), events.transaction():
            with news.transaction():
                news.table("news").insert({"title": "d"})
            raise KeyError
        heard(1, "a rollback on the events' own connection")
        with self.assertRaises(KeyError), events.transaction():
            Live.notify("news", "taken back")
            raise KeyError
        heard(0, "Live.notify() belongs to the open transaction")
        # A transaction that the app begins and ends on the driver itself
        driver = news._ensure_sqlite()
        driver.execute("BEGIN")
        news.table("news").insert({"title": "e"})
        heard(0, "not committed yet, on the driver")
        driver.commit()
        heard(1, "a transaction on the driver")
        own = events._ensure_sqlite()
        own.execute("BEGIN")
        news.table("news").insert({"title": "f"})
        own.rollback()
        heard(1, "a transaction on the events' driver")

    def test_events_in_the_second_database(self) -> None:
        self.writes("second", "default")

    def test_events_in_the_first_database(self) -> None:
        self.writes("default", "second")

    def test_a_transaction_that_begins_before_the_pages_are_told(self) -> None:
        """The write is committed: what happens to the next transaction doesn't matter to it."""
        Live.use_database()
        start, conn = Live.cursor(), Db.connection()
        with conn.transaction():
            conn.after_commit(lambda: conn.execute("BEGIN"))
            conn.table("news").insert({"title": "a"})
        self.assertTrue(conn.in_transaction())
        conn.execute("ROLLBACK")
        self.assertEqual((conn.table("news").count(), len(Live.events_since(start, ["news"])["events"])), (1, 1))

    def test_only_live_events_run_after_an_end_nobody_told_of(self) -> None:
        conn = Db.connection()
        ran: list[str] = []
        conn._ensure_sqlite().execute("BEGIN")
        conn.after_commit(lambda: ran.append("mail"))
        conn._ensure_sqlite().rollback()
        conn.query("SELECT 1")
        self.assertEqual(ran, [])  # (it may have been a rollback, and it was)
        conn.execute("BEGIN")
        conn.after_commit(lambda: ran.append("mail"))
        conn.execute("COMMIT")
        self.assertEqual(ran, ["mail"])

    def test_old_events_that_can_t_be_removed_don_t_fail_the_write(self) -> None:
        Live.use_database()
        Live.cursor()
        Db.connection().execute(
            "CREATE TRIGGER keep BEFORE DELETE ON _lyn_live_events BEGIN SELECT RAISE(ABORT, 'kept'); END"
        )
        Live.notify("news", "old")
        LiveHub._transport._retention, LiveHub._transport._last_prune = -10, 0.0
        with self.assertLogs("lyn", "ERROR"):
            self.assertGreater(Live.notify("news", "new").id, 0)
        self.assertEqual(Live.recent_events(1)[0]["payload"], "new")


PAGE = """
from lyn import Live

def total():
    Live.record_read("news")
    Live.notify("news", "came while the page was made")
    return 1

def Index():
    n = live(total())
    m = live(total())
    return <p>{n} {m}</p>
"""


class PageNumberTest(unittest.TestCase):
    def setUp(self) -> None:
        for part in (Db, Live):
            part.reset()
            self.addCleanup(part.reset)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name

    def page(self, source: str) -> str:
        folder = os.path.join(self.root, "ui", "pages")
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, "index.lynpy"), "w", encoding="utf-8") as fh:
            fh.write(source)
        answer = App(Project(self.root)).handle(Request.build(method="GET", path="/"))
        html = answer.body_string
        self.assertEqual(answer.status, 200, html)
        return html

    def numbers(self, html: str) -> list[int]:
        return [int(n) for n in re.findall(r"cursor(?:&quot;|\\?\"):\s*(\d+)", html)]

    def test_a_change_while_the_page_is_made_reaches_it(self) -> None:
        Live.channel("news")
        numbers = self.numbers(self.page(PAGE))
        self.assertEqual((len(numbers), len(set(numbers))), (2, 1), numbers)  # one number for all its live values
        self.assertEqual(len(Live.events_since(numbers[0], ["news"])["events"]), 2)

    def test_a_store_that_is_down_doesn_t_take_the_page_with_it(self) -> None:
        class Down(FakeRedis):
            def command(self, *parts: str) -> Any:
                asked.append(parts[0])
                raise ConnectionError("refused")

        asked: list[str] = []
        Live.use_redis(Down())
        with self.assertLogs("lyn", "WARNING") as logged:
            numbers = self.numbers(self.page(PAGE.replace("    Live.notify", "    # ")))
        self.assertEqual((numbers, len(logged.output), asked), ([0, 0], 1, ["GET"]))
        # A page without live values doesn't ask at all
        asked.clear()
        self.page("def Index():\n    n = state(1)\n    return <p>{n}</p>\n")
        self.assertEqual(asked, [])


class MemoryEventsTest(SharedEvents, unittest.TestCase):
    def use(self) -> None:
        pass

    test_many_events_come_in_parts = None  # (in memory there is no limit to one answer)

    def test_a_page_that_is_ahead(self) -> None:
        self.assertEqual(Live.events_since(self.start + 10**9, ["news"]), Live.events_since(self.start, ["news"]))

    def test_a_page_of_before_this_process_hears_that_all_its_channels_changed(self) -> None:
        Live.channel("jobs")
        answer = Live.events_since(self.start - 5, ["news", "jobs", "secret"])
        self.assertEqual([(e["channel"], e["payload"], e["id"]) for e in answer["events"]],
                         [("jobs", None, answer["cursor"]), ("news", None, answer["cursor"])])
        self.assertEqual(Live.events_since(answer["cursor"], ["news", "jobs"])["events"], [])  # once
        self.assertEqual(Live.events_since(0, ["news"])["events"], [])  # (0: a page that has no number)

    def test_a_page_that_was_away_for_long_hears_it_too(self) -> None:
        first = Live.notify("jobs", 0).id
        for i in range(LiveHub.MAX_EVENTS):
            Live.notify("jobs", i)
        self.assertEqual([e["channel"] for e in Live.events_since(first - 1, ["news"])["events"]], ["news"])
        self.assertEqual(Live.events_since(first, ["news"])["events"], [])  # (nothing it needs is gone)


if __name__ == "__main__":
    unittest.main()
