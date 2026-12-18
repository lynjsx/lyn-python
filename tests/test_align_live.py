"""Live events shared by the processes of an app, through a table and through Redis.

LYN_TEST_REDIS="host:port" runs the Redis tests against that server too (its keys start with lyntest:).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from typing import Any

from lyn import Cache, Db, Live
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
                self.number += 1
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

    def setUp(self) -> None:
        Db.reset()
        Live.reset()
        self.root = tempfile.mkdtemp(prefix="lyn_live_")
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.use()
        Live.channel("news")
        self.start = Live.cursor()

    def tearDown(self) -> None:
        Live.reset()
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
        Live.use_redis(store)


class MemoryEventsTest(SharedEvents, unittest.TestCase):
    def use(self) -> None:
        pass

    test_many_events_come_in_parts = None  # (in memory there is no limit to one answer)

    def test_a_page_that_is_ahead(self) -> None:
        self.assertEqual(Live.events_since(999, ["news"])["cursor"], 0)


if __name__ == "__main__":
    unittest.main()
