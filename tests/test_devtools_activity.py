"""Studio's Activity tab: the Live Hub, the schedules with Run now, and the mails, with what is kept for them and where."""

from __future__ import annotations

import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from datetime import datetime, timedelta
from email import message_from_string
from typing import Any
from unittest.mock import patch
from zoneinfo import ZoneInfo

from devtools_base import DevtoolsCase, Studio, call, data, together
from test_devtools_shapes import problem, shapes
from lyn import App, AsgiApp, Auth, Cache, Db, LiveHub, Mail, Queue, Schedule
from lyn import _fs, activity_store, task_runs
from lyn.activity_store import ActivityStore, in_tests
from lyn.cli import Cli
from lyn.integrations.django import DjangoAdapter
from lyn.runtime.live_transports import RedisTransport

HERE = os.path.dirname(os.path.abspath(__file__))
SECRET_ADDRESS = "redis://app:S3cr/et@1@cache.internal:6379/0"
NEW_ACTIONS = {"live": "GET", "live/send": "POST", "schedules": "GET", "schedules/run": "POST", "mail": "GET", "mail/message": "GET", "mail/clear": "POST", "db/connections": "GET"}


class ActivityCase(DevtoolsCase):
    def setUp(self) -> None:
        super().setUp()
        self.shapes = shapes()

    def fits(self, action: str, answer: Any) -> Any:
        self.assertIsNone(problem(self.shapes[action], answer, action, set()))
        return answer

    def keeping(self, app: App) -> Studio:
        """Studio of an app whose process keeps mails and runs as `lynpy serve` does."""
        with patch.object(activity_store, "in_tests", lambda: False):
            ActivityStore.keep_in(app.project.config.cache_path)
        st = Studio(app)
        st.get("overview")
        return st

    def studio_dir(self, *rest: str) -> str:
        return os.path.join(self.root, ".lyn-cache", "studio", *rest)


class GuardsTest(ActivityCase):
    def test_every_new_action_with_every_guard(self) -> None:
        app = self.app()
        for action, method in NEW_ACTIONS.items():
            path = f"/_lyn/studio/api/{action}"
            body = {} if method == "POST" else None
            with self.subTest(action):
                own = Studio.HEADERS
                self.assertEqual(call(app, method, path, own, body, peer="203.0.113.7").status, 404)
                for change, status in (
                    ({"x-lyn-studio": "0"}, 403), ({"sec-fetch-site": "cross-site"}, 404), ({"sec-fetch-site": "same-site"}, 403),
                    ({"origin": "http://evil.example"}, 404), ({"host": "evil.example"}, 404), ({"x-forwarded-for": "198.51.100.1"}, 404),
                ):  # fmt: skip
                    self.assertEqual(call(app, method, path, {**own, **change}, body).status, status, change)
                if method == "POST":
                    self.assertEqual(call(app, "GET", path, own).status, 405)
                    self.assertEqual(call(app, "POST", path, {**own, "content-type": "text/plain"}, b"{}").status, 415)
                    self.assertEqual(call(app, "POST", path, own, [1]).status, 400)

    def test_what_this_port_has_not(self) -> None:
        st = Studio(self.app())
        for action in ("workflows", "workflows/run", "traces", "traces/trace", "traces/clear"):
            for method in ("GET", "POST"):
                res = st.ask(method, action, None if method == "GET" else {})
                self.assertEqual((res.status, data(res)["error"]), (404, "Unknown studio endpoint"))


class LiveTest(ActivityCase):
    def test_nothing_yet(self) -> None:
        out = self.fits("live", Studio(self.app()).get("live"))
        self.assertEqual((out["transport"], out["scope"], out["history"], out["payloads"], out["error"], out["channels"], out["events"]), ("memory", "process", "all", True, None, [], []))

    def test_channels_and_events(self) -> None:
        LiveHub.channel("orders")
        LiveHub.channel("chat:*")
        LiveHub.notify("late", 1)
        LiveHub.notify("chat:7", {"b": 1, "a": "é"})
        LiveHub.notify("orders")
        out = self.fits("live", Studio(self.app()).get("live"))
        self.assertEqual([(c["name"], c["pattern"], c["subscribers"]) for c in out["channels"]], [("orders", False, None), ("chat:*", True, None), ("chat:7", False, None), ("late", False, None)])
        self.assertEqual([(e["channel"], e["event"], e["payload"]) for e in out["events"]], [("orders", None, "null"), ("chat:7", None, '{"b": 1, "a": "é"}'), ("late", None, "1")])
        self.assertLess(abs(out["events"][0]["createdAt"] - time.time()), 5)

    def test_what_is_sent(self) -> None:
        LiveHub.channel("orders")
        st = Studio(self.app())
        for text, kept in (
            ('{"n": 9007199254740993, "z": 1, "a": []}', '{"n": 9007199254740993, "z": 1, "a": []}'), ("", "null"), (" \r\n\t", "null"), (None, "null"),
            ('"</script>"', '"</script>"'), ('"\\u0000"', '"\\u0000"'), ("{}", "{}"), ("0.1", "0.1"), ('"\\ud800"', '"\ufffd"'),
        ):  # fmt: skip
            with self.subTest(text):
                status, out = st.post("live/send", {"channel": " orders ", "payload": text})
                self.assertEqual((status, self.fits("live/send", out)["registered"]), (200, True))
                newest = st.get("live")["events"][0]
                self.assertEqual((newest["channel"], newest["payload"]), ("orders", kept))
        self.assertEqual(st.post("live/send", {"channel": "nobody"})[1], {"ok": True, "registered": False})
        LiveHub.channel("chat:*")
        self.assertTrue(st.post("live/send", {"channel": "chat:7"})[1]["registered"])

    def test_what_is_refused(self) -> None:
        LiveHub.channel("chat:*")
        st = Studio(self.app())
        deep = "[" * 100_000
        for body, status, said in (
            ({}, 400, "A channel is required"), ({"channel": "  "}, 400, "A channel is required"), ({"channel": ["a"]}, 422, '"channel" must be text'),
            ({"channel": "chat:*"}, 422, '"chat:*" stands for many channels: write the name of one'),
            ({"channel": "a", "payload": "{bad"}, 422, '"payload" isn\'t valid JSON'), ({"channel": "a", "payload": "NaN"}, 422, '"payload" isn\'t valid JSON'),
            ({"channel": "a", "payload": "1e400"}, 422, '"payload" isn\'t valid JSON'), ({"channel": "a", "payload": deep[:9_000]}, 422, '"payload" isn\'t valid JSON'),
            ({"channel": "a", "payload": "[" * 200 + "]" * 200}, 422, '"payload" isn\'t valid JSON'), ({"channel": "a", "payload": "1" * 5000}, 422, '"payload" isn\'t valid JSON'),
            ({"channel": "a", "payload": "\0"}, 422, '"payload" isn\'t valid JSON'), ({"channel": "a", "payload": {"a": 1}}, 422, '"payload" must be text'),
            ({"channel": "a", "payload": "\u00a0"}, 422, '"payload" isn\'t valid JSON'),
            ({"channel": "a", "payload": '"' + "x" * (64 * 1024 - 1) + '"'}, 422, '"payload" is longer than 64 KiB'),
            ({"channel": "a", "payload": '"' + "é" * (32 * 1024) + '"'}, 422, '"payload" is longer than 64 KiB'),
            ({"channel": "a", "payload": "x" * (64 * 1024 + 1)}, 422, '"payload" is longer than 64 KiB'),
        ):  # fmt: skip
            with self.subTest(str(body)[:60]):
                got, out = st.post("live/send", body)
                self.assertEqual((got, out["error"]), (status, said))
        self.assertEqual(st.get("live")["events"], [])
        self.assertEqual(st.post("live/send", {"channel": "a", "payload": '"' + "x" * (64 * 1024 - 2) + '"'})[0], 200)

    def test_limits(self) -> None:
        st = Studio(self.app())
        for i in range(60):
            LiveHub.notify("many", i)
        self.assertEqual([e["payload"] for e in st.get("live")["events"]], [str(n) for n in range(59, 9, -1)])
        LiveHub.notify("long", "é" * 5000)
        shown = st.get("live")["events"][0]["payload"]
        self.assertTrue(shown.endswith("é…"))
        self.assertEqual(len(shown[:-1].encode("utf-8")), 8191)  # (a character isn't cut in two)
        LiveHub.notify("fits", "x" * 8190)
        self.assertEqual(len(st.get("live")["events"][0]["payload"]), 8192)
        for i in range(250):
            LiveHub.channel(f"c{i:03}")
        self.assertEqual([c["name"] for c in st.get("live")["channels"]], [f"c{i:03}" for i in range(200)])

    def test_in_a_table(self) -> None:
        Db.connect(os.path.join(self.root, "app.sqlite"))
        LiveHub.use_database()
        st = Studio(self.app())
        out = self.fits("live", st.get("live"))
        self.assertEqual((out["transport"], out["scope"], out["events"], Db.connection().tables()), ("database", "shared", [], []))
        self.assertEqual(st.post("live/send", {"channel": "a", "payload": '{"n": 9007199254740993}'})[0], 200)
        LiveHub.notify("b")
        LiveHub.notify("a", "é" * 1000)
        LiveHub.notify("a", "é" * 9000)
        Db.connection().execute("INSERT INTO _lyn_live_events (channel, payload, created_at) VALUES ('b', '{half', 5)")
        out = self.fits("live", st.get("live"))
        self.assertEqual([c["name"] for c in out["channels"]], ["b", "a"])
        self.assertEqual([e["payload"][-2:] for e in out["events"]], ["lf", "\\…", "é\"", "ll", "3}"])
        Db.connect(":memory:")
        self.assertEqual((st.get("live")["scope"], Db.connection().tables()), ("process", []))
        import sqlite3

        Db.connect(native=sqlite3.connect(os.path.join(self.root, "own.sqlite")), dialect="sqlite")  # a connection of the app's making
        self.assertEqual(st.get("live")["scope"], "shared")

    def test_in_redis(self) -> None:
        class Store:
            prefix = "lyn:"
            rows = [f'{n} {json.dumps({"channel": f"c{n % 2}", "payload": {"n": n}, "ts": 1700000000 + n})}' for n in range(70, 0, -1)]

            def command(self, *parts: str) -> Any:
                assert parts[:2] == ("ZREVRANGE", "lyn:live:events"), parts
                return self.rows[: int(parts[3]) + 1]

        LiveHub.use_transport(RedisTransport(Store()))
        out = self.fits("live", Studio(self.app()).get("live"))
        self.assertEqual((out["transport"], out["scope"], len(out["events"]), out["events"][0]["payload"]), ("redis", "shared", 50, '{"n": 70}'))
        self.assertEqual([c["name"] for c in out["channels"]], ["c0", "c1"])

    def test_a_store_that_is_down(self) -> None:
        class Down:
            def listing(self, events: int, among: int) -> Any:
                raise ConnectionError(f"can't reach {SECRET_ADDRESS}")

            def publish(self, *args: Any) -> int:
                raise ConnectionError(f"can't reach {SECRET_ADDRESS}")

        LiveHub.channel("orders")
        LiveHub.use_transport(Down())
        st = Studio(self.app())
        out = self.fits("live", st.get("live"))
        self.assertEqual((out["transport"], out["events"], out["scope"], [c["name"] for c in out["channels"]]), ("Down", None, "process", ["orders"]))
        self.assertEqual(out["error"], "can't reach redis://••••••••@cache.internal:6379/0")
        status, said = st.post("live/send", {"channel": "orders"})
        self.assertEqual((status, said["error"]), (500, "The event wasn't published: the server's log says why"))

    def test_a_transport_of_the_apps_own_that_lists_nothing(self) -> None:
        class Mine:
            def publish(self, *args: Any) -> int:
                return 1

        LiveHub.use_transport(Mine())
        out = self.fits("live", Studio(self.app()).get("live"))
        self.assertEqual((out["events"], out["error"]), (None, "Mine has no listing(), so its events can't be shown"))


# What a scheduled task can do to the process it runs in, and what tells that it ran
TASKS = """
import os, shutil, subprocess, sys, time
from lyn import Auth, Cache, Db, Mail, Schedule

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
Cache.use(Cache.FileStore(os.path.join(ROOT, "cache")))
Db.connect(os.path.join(ROOT, "app.sqlite"))


def note(text):
    with open(os.path.join(ROOT, "notes"), "a") as fh:
        fh.write(text + "\\n")


def wait():
    note("began")
    for _ in range(600):
        if os.path.exists(os.path.join(ROOT, "go")) or not os.path.isdir(ROOT):
            break
        time.sleep(0.05)
    if os.path.isdir(ROOT):
        note("ended")


def fails():
    raise RuntimeError("can't reach redis://app:S3cr/et@1@cache.internal:6379/0")


def silent():
    raise ValueError


def leaves_open():
    Db.connection().execute("CREATE TABLE IF NOT EXISTS kept (n INTEGER)")
    Db.connection().execute("BEGIN")
    Db.connection().execute("INSERT INTO kept VALUES (1)")


def starts():
    note(str(subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"]).pid))
    os.kill(os.getpid(), 9)


def prints():
    print("printed by the task")
    print("and as an error", file=sys.stderr)
    return "x"


def sends():
    Mail.deliver(to="ann@example.com", subject="From a task", text="x")


Schedule.cron("fine", "0 3 * * *", lambda: note("fine"), timezone="Asia/Tokyo")
Schedule.cron("fine", "0 3 * * *", lambda: note("the second fine"))
Schedule.cron("fails", "@@" and "0 0 31 2 *", fails)
Schedule.cron("silent", "* * * * *", silent)
Schedule.cron("waits", "* * * * *", wait, without_overlapping=True)
Schedule.cron("exits", "* * * * *", lambda: sys.exit(3), without_overlapping=True)
Schedule.cron("crashes", "* * * * *", lambda: os.kill(os.getpid(), 9), without_overlapping=True)
Schedule.cron("cleans", "* * * * *", lambda: shutil.rmtree(os.environ["TMPDIR"], ignore_errors=True))
Schedule.cron("starts", "* * * * *", starts, without_overlapping=True)
Schedule.cron("prints", "* * * * *", prints)
Schedule.cron("who", "* * * * *", lambda: note(repr(Auth.user())))
Schedule.cron("open", "* * * * *", leaves_open)
Schedule.cron("time", "* * * * *", lambda now: note(now.isoformat()), timezone="UTC")
Schedule.cron("sends", "* * * * *", sends)
Schedule.cron("about", "* * * * *", lambda: note(repr((os.getsid(0) == os.getpid(), os.fstat(0).st_rdev == os.stat(os.devnull).st_rdev, os.fstat(1).st_ino == os.fstat(2).st_ino))))
"""


class SchedulesTest(ActivityCase):
    def setUp(self) -> None:
        super().setUp()
        temp = self.folder()  # (each app's tasks have lock files in the temporary folder)
        for change in (patch.dict(os.environ, {"TMPDIR": temp, "TEMP": temp}), patch.object(tempfile, "tempdir", temp)):
            change.start()
            self.addCleanup(change.stop)
        self.tasks_app = self.app({"bootstrap": "app/bootstrap.py"}, files={"app/bootstrap.py": TASKS})
        self.st = self.keeping(self.tasks_app)

    def tearDown(self) -> None:
        self.write("go", "")  # no task outlives its test: it writes in the folder that goes now
        for thread in threading.enumerate():
            if thread.name == "lyn-task-run":  # (waits for the end of a task's process)
                thread.join(20)

    def notes(self) -> list[str]:
        path = os.path.join(self.root, "notes")
        return self.read(path).splitlines() if os.path.exists(path) else []

    def tasks(self) -> dict[str, dict[str, Any]]:
        return {t["id"].split(":", 1)[1] + ("2" if t["id"] == "1:fine" else ""): t for t in self.fits("schedules", self.st.get("schedules"))["tasks"]}

    def run_now(self, name: str) -> tuple[int, Any]:
        status, out = self.st.post("schedules/run", {"id": self.tasks()[name]["id"]})
        return status, self.fits("schedules/run", out) if status == 200 else out

    def until(self, what: Any, seconds: float = 20) -> None:
        end = time.monotonic() + seconds
        while not what():
            self.assertLess(time.monotonic(), end, "it took too long")
            time.sleep(0.02)

    def test_the_list(self) -> None:
        tasks = self.tasks()
        self.assertEqual([t["id"] for t in tasks.values()][:3], ["0:fine", "1:fine", "2:fails"])
        fine = tasks["fine"]
        self.assertEqual((fine["name"], fine["description"], fine["expression"], fine["timezone"], fine["problem"], fine["running"], fine["lastRun"]), ("fine", None, "0 3 * * *", "Asia/Tokyo", None, False, None))
        following = datetime.fromtimestamp(fine["nextRun"], ZoneInfo("Asia/Tokyo"))
        self.assertEqual((following.hour, following.minute), (3, 0))
        self.assertTrue(0 < fine["nextRun"] - time.time() <= 86400)
        self.assertEqual((tasks["fine2"]["timezone"], tasks["fails"]["nextRun"], tasks["fails"]["problem"]), (None, None, None))

    def test_one_that_can_not_be_read_does_not_break_the_list(self) -> None:
        Schedule.tasks()[0].expression = "not a cron"
        Schedule.tasks()[1].expression = "a b c d redis://app:S3cr/et@1@h"
        tasks = list(self.tasks().values())
        self.assertIn("isn't a cron expression", tasks[0]["problem"])
        self.assertEqual((tasks[0]["nextRun"], tasks[3]["problem"]), (None, None))
        self.assertNotIn("S3cr", tasks[1]["problem"])
        with patch.object(Schedule, "next_runs", side_effect=OverflowError):
            self.assertEqual(self.tasks()["who"]["problem"], "OverflowError")

    def test_the_next_run(self) -> None:
        def following(expression: str, after: datetime) -> str | None:
            Schedule.reset()
            Schedule.cron("x", expression, lambda: None)
            return next((d.strftime("%Y-%m-%d %H:%M") for d in Schedule.next_runs(Schedule.tasks()[0], after=after)), None)

        for expression, after, wanted in (
            ("0 0 29 2 *", datetime(2026, 12, 23), "2028-02-29 00:00"), ("0 0 29 2 *", datetime(2096, 3, 1), "2104-02-29 00:00"), ("* * * * *", datetime(2026, 1, 1, 10, 0, 59), "2026-01-01 10:01"), ("0 0 31 2 *", datetime(2026, 1, 1), None),
        ):  # fmt: skip
            started = time.monotonic()
            self.assertEqual(following(expression, after), wanted, expression)
            self.assertLess(time.monotonic() - started, 5)

    def test_run_now(self) -> None:
        before = time.time()
        self.assertEqual(self.run_now("fine2"), (200, {"ok": True, "status": "ran", "durationMs": self.tasks()["fine2"]["lastRun"]["durationMs"], "error": None}))
        self.assertEqual(self.notes(), ["the second fine"])  # not the other one of that name
        tasks = self.tasks()
        self.assertIsNone(tasks["fine"]["lastRun"])
        last = tasks["fine2"]["lastRun"]
        self.assertEqual((last["status"], last["error"]), ("ran", None))
        self.assertTrue(int(before) <= last["startedAt"] <= time.time())

    def test_unknown_and_wrong_ids(self) -> None:
        for body, status, said in (({}, 400, "An id is required"), ({"id": " "}, 400, "An id is required"), ({"id": "0:other"}, 404, "No task has this id"), ({"id": 0}, 404, "No task has this id"),
                                   ({"id": "9:fine"}, 404, "No task has this id"), ({"id": ["0:fine"]}, 422, '"id" must be an id: a whole number or text')):  # fmt: skip
            got, out = self.st.post("schedules/run", body)
            self.assertEqual((got, out["error"]), (status, said))
        self.assertEqual(self.notes(), [])

    def test_a_task_that_fails(self) -> None:
        with self.quiet_child():
            status, out = self.run_now("fails")
            self.assertEqual((status, out["ok"], out["status"], out["error"]), (200, False, "failed", "can't reach redis://••••••••@cache.internal:6379/0"))
            self.assertEqual(self.tasks()["fails"]["lastRun"]["error"], out["error"])
            self.assertEqual(self.run_now("silent")[1]["error"], "The task failed")

    def quiet_child(self) -> Any:
        """The tracebacks of the task's process go to this file instead of the test's output."""
        real = subprocess.Popen
        log = open(os.path.join(self.root, "log"), "a+")
        self.addCleanup(log.close)
        self.log = log
        return patch.object(task_runs.subprocess, "Popen", lambda *a, **k: real(*a, **{**k, "stdout": log, "stderr": log}))

    def test_one_that_ends_its_process(self) -> None:
        for name, said in (("exits", "The task ended its process (exit code 3)"), ("crashes", "The task ended its process (SIGKILL)")):
            for _ in range(2):  # (again: its lock was given back)
                status, out = self.run_now(name)
                self.assertEqual((status, out["status"], out["durationMs"], out["error"]), (200, "failed", None, said))
            task = self.tasks()[name]
            self.assertEqual((task["running"], task["lastRun"]["status"], task["lastRun"]["durationMs"], task["lastRun"]["error"]), (False, "failed", None, "The task's process ended before it finished"))
            self.assertTrue(Cache.add(f"lyn:schedule:{name}", 1))
            Cache.forget(f"lyn:schedule:{name}")

    def test_what_it_prints_is_for_the_log(self) -> None:
        with self.quiet_child():
            status, out = self.run_now("prints")
        self.assertEqual((status, set(out)), (200, {"ok", "status", "durationMs", "error"}))
        self.log.seek(0)
        self.assertRegex(self.log.read(), r"(?s)printed by the task.*and as an error|and as an error.*printed by the task")

    def test_it_runs_as_from_the_scheduler(self) -> None:
        self.users(("Root", "admin"))
        self.st.post("impersonation/start", {"id": 1})
        self.run_now("who")
        self.run_now("time")
        nobody, when = self.notes()
        self.assertEqual(nobody, "None")
        self.assertLess(abs(datetime.fromisoformat(when).timestamp() - time.time()), 30)
        self.assertTrue(when.endswith("+00:00"))

    def test_a_transaction_it_left_open_is_rolled_back(self) -> None:
        self.assertEqual(self.run_now("open")[1]["status"], "ran")
        self.assertEqual(self.st.post("db/query", {"sql": "SELECT COUNT(*) AS n FROM kept"})[1]["rows"], [{"n": 0}])

    def test_one_that_is_running(self) -> None:
        with patch.object(task_runs, "WAIT", 0.3):
            self.assertEqual(self.run_now("waits")[1], {"ok": True, "status": "running", "durationMs": None, "error": None})
        self.until(lambda: self.notes() == ["began"])
        self.until(lambda: self.tasks()["waits"]["running"])
        self.assertEqual(self.tasks()["waits"]["lastRun"], None)
        self.assertEqual(self.run_now("waits")[1], {"ok": False, "status": "skipped", "durationMs": None, "error": "Not run: it is still running"})
        self.assertEqual(self.run_now("fine")[1]["status"], "ran")  # another one
        # The scheduler leaves it alone too: the lock is the one it takes
        task = next(t for t in Schedule.tasks() if t.name == "waits")
        self.assertEqual(Schedule.run_task(task, datetime.now())["status"], "skipped")
        self.write("go", "")
        self.until(lambda: self.tasks()["waits"]["lastRun"])
        self.assertEqual((self.tasks()["waits"]["running"], self.tasks()["waits"]["lastRun"]["status"], self.notes()), (False, "ran", ["began", "fine", "ended"]))
        self.assertEqual(self.run_now("waits")[1]["status"], "ran")

    def test_twice_at_once(self) -> None:
        out = together(lambda: self.run_now("waits")[1]["status"], lambda: self.run_now("waits")[1]["status"], lambda: (self.until(self.notes), time.sleep(1), self.write("go", "")) and None)
        self.assertEqual(sorted(s for s in out if s), ["ran", "skipped"])
        self.assertEqual(self.notes(), ["began", "ended"])

    def test_the_scheduler_ran_it_in_this_minute(self) -> None:
        """Neither counts as the other's run."""
        minute = datetime(2030, 1, 1, 12, 0)
        who = [t for t in Schedule.tasks() if t.name == "who"]
        with patch.object(Schedule, "due_tasks", lambda now: who):
            self.assertEqual(Schedule.run_due(minute), ["who"])
            self.assertEqual(self.run_now("who")[1]["status"], "ran")
            self.assertEqual(Schedule.run_due(minute), ["who"])
        self.assertEqual(self.notes(), ["None"] * 3)

    def test_under_a_server_with_one_worker(self) -> None:
        """A WSGI or ASGI server's worker isn't held for half a minute: its server may end it."""
        waited = []
        with patch.object(task_runs, "run_now", lambda root, wanted, wait: waited.append(wait) or {"ok": True, "status": "running", "durationMs": None, "error": None}):
            self.run_now("fine")
            environ = {"REQUEST_METHOD": "POST", "PATH_INFO": "/_lyn/studio/api/schedules/run", "HTTP_HOST": "localhost:8080", "REMOTE_ADDR": "127.0.0.1", "HTTP_X_LYN_STUDIO": "1", "CONTENT_TYPE": "application/json"}
            from io import BytesIO

            body = b'{"id": "0:fine"}'
            self.tasks_app({**environ, "CONTENT_LENGTH": str(len(body)), "wsgi.input": BytesIO(body), "wsgi.url_scheme": "http"}, lambda status, headers: None)
        self.assertEqual(waited, [task_runs.WAIT, task_runs.WAIT_IN_WORKER])
        self.assertEqual((task_runs.WAIT, task_runs.WAIT_IN_WORKER), (30.0, 3.0))

    def test_it_gets_none_of_the_servers_sockets(self) -> None:
        with socket.create_server(("127.0.0.1", 0)) as server:
            port = server.getsockname()[1]
            with patch.object(task_runs, "WAIT", 0.2):
                self.run_now("waits")
            self.until(self.notes)
        with socket.create_server(("127.0.0.1", port)):  # (free at once, though the task still runs)
            self.assertTrue(self.tasks()["waits"]["running"])

    @unittest.skipIf(os.name == "nt", "Windows has no sessions")
    def test_what_its_process_has(self) -> None:
        """A session of its own, nothing to read, and everything it prints where the server's errors go. It finds Lyn
        though the server was started elsewhere, by a program that has it on its own path."""
        before = os.getcwd()
        self.addCleanup(os.chdir, before)
        os.chdir(self.folder())
        with patch.dict(os.environ):
            os.environ.pop("PYTHONPATH", None)
            self.assertEqual(self.run_now("about")[1]["status"], "ran")
        self.assertEqual(self.notes(), ["(True, True, True)"])

    def test_nothing_is_left_of_a_long_one(self) -> None:
        def answers() -> list[str]:
            return [name for name in os.listdir(_fs.private_temp("task-runs")) if name.endswith(".json")]

        for name in ("waits", "fine"):
            with patch.object(task_runs, "WAIT", 0.0):
                self.assertEqual(self.run_now(name)[1]["status"], "running")
            self.assertEqual(len(answers()), 1)
            self.write("go", "")
            self.until(lambda: not answers())

    def test_an_answer_file_that_is_gone_already(self) -> None:
        """Another process of the app cleans up what is left too."""
        path = self.write("answer.json", "{}")
        for _ in range(2):
            task_runs._remove(path)
            self.assertFalse(os.path.exists(path))

    def test_a_process_that_can_not_be_started(self) -> None:
        for where, error in (("python", lambda: "/no/such/python"), ("private_temp", self.raises(PermissionError("somebody else's")))):
            with patch.object(task_runs, where, error):
                out = self.run_now("fine")[1]
            self.assertEqual((out["ok"], out["status"]), (False, "failed"))
            self.assertRegex(out["error"], "The task's process can't be started: .*(No such file|somebody else's)")
        self.assertEqual(os.listdir(_fs.private_temp("task-runs")), [])

    @staticmethod
    def raises(error: Exception) -> Any:
        def fail(*args: Any, **kwargs: Any) -> Any:
            raise error

        return fail

    def test_a_task_only_this_process_knows(self) -> None:
        Schedule.cron("mine", "* * * * *", lambda: None)
        self.assertIn("doesn't know this task", self.run_now("mine")[1]["error"])

    def test_a_result_that_nobody_waits_for(self) -> None:
        folder = _fs.private_temp("task-runs")
        old, new, unused, other = (os.path.join(folder, name) for name in ("0ld.json", "n3w.json", "0ld.lock", "other"))
        for path in (old, new, unused, other):
            self.write(path, "{}")
            self.addCleanup(lambda p=path: os.path.exists(p) and os.remove(p))
        os.utime(old, (1, 1))
        os.utime(unused, (1, 1))
        os.utime(other, (1, 1))
        gone = os.path.join(folder, "g0ne.json")
        os.symlink(os.path.join(self.root, "nothing"), gone)  # as one that another process removes at the same moment
        self.addCleanup(os.remove, gone)
        self.assertEqual(self.run_now("fine")[1]["status"], "ran")
        self.assertEqual([os.path.exists(path) for path in (old, new, unused, other)], [False, True, False, True])
        (used,) = [os.path.join(folder, name) for name in os.listdir(folder) if name.endswith(".lock")]
        os.utime(used, (1, 1))
        task_runs.child(self.root, self.write("run.json", json.dumps({"id": "0:fine"})))
        self.assertLess(time.time() - os.path.getmtime(used), 60)
        task_runs._answer(os.path.join(folder, "gone.json"), {"status": "ran"})
        self.assertFalse(os.path.exists(os.path.join(folder, "gone.json")))
        short = self.write("short.json", json.dumps({"lock": "x" * 500}))
        task_runs._answer(short, {"status": "ran"})
        self.assertEqual(task_runs._read(short), {"status": "ran"})
        self.write(new, "[1]")
        self.assertEqual(task_runs._read(new), {})
        self.write(new, "{bad")
        self.assertEqual(task_runs._taken_back(new), {})

    def test_a_lock_that_can_not_be_given_back(self) -> None:
        died = {"lock": "lyn:schedule:x", "mark": "its own"}
        path = self.write("r.json", json.dumps(died))
        for store in (Cache.MemoryStore(), Cache.FileStore(os.path.join(self.root, "locks"))):
            Cache.use(store)
            Cache.add("lyn:schedule:x", "another run's")
            self.assertEqual(task_runs._taken_back(path), died)
            self.assertFalse(Cache.add("lyn:schedule:x", 1), "the lock of another run isn't that of the one that died")
            self.write("r.json", json.dumps(died))
        Cache.use(type("Broken", (), {"forget_if": self.raises(OSError("down"))})())
        self.assertEqual(task_runs._taken_back(path), died)

    def test_the_lock_of_a_task_that_ended_is_left_alone(self) -> None:
        """It has given it back itself, and the one there now is another run's."""
        Cache.use(Cache.FileStore(os.path.join(self.root, "cache")))
        Cache.add("lyn:schedule:x", "m")
        task_runs._taken_back(self.write("r.json", '{"lock": "lyn:schedule:x", "mark": "m", "status": "ran"}'))
        self.assertFalse(Cache.add("lyn:schedule:x", 1))
        task_runs._taken_back(self.write("r.json", '{"lock": "lyn:schedule:x", "mark": "m"}'))
        self.assertTrue(Cache.add("lyn:schedule:x", 1))

    def test_the_request_of_a_server_that_died(self) -> None:
        folder = _fs.private_temp("task-runs")
        gone = subprocess.Popen([sys.executable, "-c", ""])
        gone.wait()
        dead, alive, fresh, odd = (os.path.join(folder, f"{pid}-{n}ab.json") for n, pid in enumerate((gone.pid, os.getpid(), gone.pid, "9" * 40)))
        lock, other = os.path.join(folder, f"{gone.pid}-4ab.lock"), os.path.join(folder, "notes-5ab.json")
        for path in (dead, alive, fresh, odd, lock, other):
            self.write(path, "{}")
            self.addCleanup(task_runs._remove, path)
        for path in (dead, alive, odd, lock, other):
            os.utime(path, (time.time() - 90,) * 2)
        task_runs._remove_old(folder)
        self.assertEqual([os.path.exists(path) for path in (dead, alive, fresh, odd, lock, other)], [False, True, True, False, True, True])
        with patch.object(os, "kill", side_effect=PermissionError):  # (another account's program has the number: it may be waiting)
            self.assertTrue(task_runs._is_waited_for("1234-6ab.json"))
        os.utime(lock, (time.time() - 8 * 86_400,) * 2)
        task_runs._remove_old(folder)
        self.assertFalse(os.path.exists(lock))

    def test_a_task_that_removes_the_temporary_files(self) -> None:
        status, out = self.run_now("cleans")
        self.assertEqual((status, out["status"], "result is gone" in out["error"]), (200, "failed", True), out)

    def test_a_program_that_a_task_started_doesn_t_keep_its_lock(self) -> None:
        for _ in range(2):  # (the second one runs though the first one's program still does)
            self.assertEqual(self.run_now("starts")[1]["error"], "The task ended its process (SIGKILL)")
        self.assertEqual(len(self.notes()), 2)
        for pid in self.notes():
            os.kill(int(pid), 9)

    def test_its_locks_are_free_when_it_shows_as_ended(self) -> None:
        Schedule.reset()
        store = ActivityStore(os.path.join(self.root, "kept"))
        store.renew()
        self.addCleanup(ActivityStore.keep_in, None)
        with patch("lyn.activity_store.in_tests", lambda: False):
            ActivityStore.keep_in(os.path.join(self.root, "kept"))
        for name, work in (("fine", lambda: 1), ("fails", lambda: 1 / 0)):
            Schedule.reset()
            Schedule.every_minute(name, work, without_overlapping=True)
            seen: list[Any] = []

            def release() -> None:
                (run,) = store.runs().values()
                seen.append((run["running"], Cache.add(f"lyn:schedule:{name}", 1)))

            Schedule.run_task(Schedule.tasks()[0], datetime.now(), release=release)
            self.assertEqual(seen, [(True, True)])  # once, while it still shows as running
            (run,) = store.runs().values()
            self.assertEqual((run["running"], run["last"]["status"]), (False, "ran" if name == "fine" else "failed"))
            Cache.forget(f"lyn:schedule:{name}")
            for file in os.listdir(os.path.join(self.root, "kept", "studio")):
                if file == "schedule.json":
                    os.remove(os.path.join(self.root, "kept", "studio", file))

    def test_a_full_disk_doesn_t_stop_a_task(self) -> None:
        store = ActivityStore(os.path.join(self.root, "kept"))
        store.renew()
        with patch("lyn.activity_store.os.write", self.raises(OSError(28, "No space left on device"))):
            self.assertIsNone(store.run_started("a" * 40))
        self.assertEqual(os.listdir(os.path.join(self.root, "kept", "studio", "runs")), [])

    def test_a_lock_whose_store_is_down(self) -> None:
        Schedule.reset()
        ran = []
        Schedule.cron("locked", "* * * * *", lambda: ran.append(1), without_overlapping=True)
        Schedule.cron("free", "* * * * *", lambda: ran.append(2))
        Cache.use(type("Broken", (), {"add": self.raises(OSError("down"))})())
        self.assertEqual((Schedule.run_due(), ran), (["free"], [2]))
        self.assertEqual(Schedule.run_task(Schedule.tasks()[0], datetime.now()), {"status": "failed", "durationMs": None, "error": "down"})

    def test_the_python_that_runs_it(self) -> None:
        self.assertEqual(task_runs.python(), sys.executable)
        with patch.object(sys, "executable", None):
            self.assertTrue(os.path.isfile(task_runs.python()))
        with patch.object(sys, "executable", "/usr/sbin/uwsgi"):
            self.assertRegex(os.path.basename(task_runs.python()), "^python")
            self.assertTrue(os.path.isfile(task_runs.python()))
            with patch.object(sys, "prefix", "/no/such"):
                self.assertEqual(task_runs.python(), "python")
            with patch.object(os, "name", "nt"), patch.object(sys, "prefix", "/no/such"):
                self.assertEqual(task_runs.python(), "python.exe")
        self.assertEqual((task_runs._signal(15), task_runs._signal(250)), ("SIGTERM", "signal 250"))

    def test_the_child_in_this_process(self) -> None:
        """(What the tests above run in processes of their own.)"""
        for name, wanted in (("fine", "ran"), ("silent", "failed"), ("open", "ran"), ("waits", "ran")):
            self.write("go", "")
            path = self.write("run.json", json.dumps({"id": self.tasks()[name]["id"]}))
            with patch.object(sys, "argv", ["lynpy"]):
                self.assertEqual(Cli.run(["schedule:run", self.root, f"--studio={path}"]), 0)
            self.assertEqual(json.loads(self.read(path))["status"], wanted)
            self.assertFalse(Db.connection().in_transaction(), name)
        path = self.write("run.json", json.dumps({"id": "5:none"}))
        task_runs.child(self.root, path)
        self.assertEqual(json.loads(self.read(path))["status"], "failed")
        name = next(t for t in Schedule.tasks() if t.name == "waits")
        Cache.add(Schedule.lock_name(name), 1)
        path = self.write("run.json", json.dumps({"id": self.tasks()["waits"]["id"]}))
        task_runs.child(self.root, path)
        self.assertEqual(json.loads(self.read(path)), {"status": "skipped", "durationMs": None, "error": "Not run: it is still running"})
        odd, even = Db.connect(":memory:", name="odd"), Db.connect(":memory:", name="even")
        with patch.object(odd, "execute", self.raises(OSError("gone"))), Db.nothing_left_open("a task"):
            odd._ensure_sqlite().execute("BEGIN")
            even.execute("BEGIN")
        self.assertEqual((odd.in_transaction(), even.in_transaction()), (True, False))  # (one that can't be ended doesn't keep the others)

    def test_a_task_that_leaves_with_its_process(self) -> None:
        """`schedule:work` may end by it a little later: until then the run isn't one that goes on."""
        task = next(t for t in Schedule.tasks() if t.name == "exits")
        with patch.object(activity_store, "in_tests", lambda: False):
            ActivityStore.keep_in(self.tasks_app.project.config.cache_path)
        with self.assertRaises(SystemExit):
            Schedule.run_task(task, datetime.now())
        shown = self.tasks()["exits"]
        self.assertEqual((shown["running"], shown["lastRun"]["status"]), (False, "failed"))
        self.assertTrue(Cache.add(Schedule.lock_name(task), 1))

    def test_two_clicks_in_one_moment(self) -> None:
        path = self.write("run.json", json.dumps({"id": "0:fine"}))
        with patch.object(task_runs, "try_lock", lambda fd: False):
            task_runs.child(self.root, path)
        self.assertEqual((json.loads(self.read(path))["status"], self.notes()), ("skipped", []))


class RunsKeptTest(ActivityCase):
    """What the store knows of runs, by files."""

    def store(self) -> ActivityStore:
        store = ActivityStore(os.path.join(self.root, ".lyn-cache"))
        store.renew()
        return store

    KEY = "a" * 40

    def test_a_run_from_beginning_to_end(self) -> None:
        store = self.store()
        run = store.run_started(self.KEY)
        self.assertEqual(store.runs(), {self.KEY: {"running": True, "last": None}})
        self.assertEqual(stat.S_IMODE(os.stat(run.file).st_mode), 0o600)
        store.run_ended(run, "ran", 12.3456, None, [self.KEY])
        self.assertEqual(store.runs()[self.KEY]["last"]["durationMs"], 12.35)
        self.assertEqual(os.listdir(self.studio_dir("runs")), [])
        self.assertEqual(stat.S_IMODE(os.stat(self.studio_dir("schedule.json")).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.studio_dir("schedule.lock")).st_mode), 0o600)
        # A run that goes on doesn't hide the last one
        again = store.run_started(self.KEY)
        self.assertEqual((store.runs()[self.KEY]["running"], store.runs()[self.KEY]["last"]["status"]), (True, "ran"))
        # A task that is gone is forgotten when another one ends
        store.run_ended(again, "failed", 1, "", ["b" * 40])
        self.assertEqual(store.runs(), {})

    def test_its_lock_goes_with_it(self) -> None:
        store = self.store()
        for end in (lambda run: store.run_ended(run, "ran", 1, None, [self.KEY]), store.run_lost):
            run = store.run_started(self.KEY)
            other = os.dup(run.fd)  # as a program has it that the task started and that goes on
            self.addCleanup(os.close, other)
            path = run.file + "2"
            os.link(run.file, path)
            end(run)
            with self.assertRaises(OSError):
                os.fstat(run.fd)
            with open(path, "rb+") as fh:
                self.assertTrue(_fs.try_lock(fh.fileno()))
            os.remove(path)
        run = store.run_started(self.KEY)
        with patch.object(activity_store, "unlock", side_effect=OSError("no locks on this disk")):
            store.run_lost(run)
        with self.assertRaises(OSError):
            os.fstat(run.fd)
        self.assertEqual((store.reason(None), store.reason("x")), ("The task failed", "x"))

    def test_the_newest_start_counts(self) -> None:
        store = self.store()
        first = store.run_started(self.KEY)
        second = store.run_started(self.KEY)
        store.run_ended(second, "ran", 1, None, [self.KEY])
        store.run_ended(first, "failed", 9, "late", [self.KEY])
        self.assertEqual(store.runs()[self.KEY]["last"]["status"], "ran")

    def test_a_process_that_died(self) -> None:
        store = self.store()
        store.run_lost(store.run_started(self.KEY))
        self.assertEqual((store.runs()[self.KEY]["running"], store.runs()[self.KEY]["last"]["error"]), (False, "The task's process ended before it finished"))
        self.assertEqual(len(os.listdir(self.studio_dir("runs"))), 1)  # (looking changes nothing)
        store.run_ended(store.run_started("b" * 40), "ran", 1, None, [self.KEY, "b" * 40])
        self.assertEqual(os.listdir(self.studio_dir("runs")), [])
        self.assertEqual({k: v["last"]["status"] for k, v in store.runs().items()}, {self.KEY: "failed", "b" * 40: "ran"})

    def test_files_that_mean_nothing(self) -> None:
        store = self.store()
        store.run_lost(store.run_started(self.KEY))
        for name, text in {"x.run": "1", f"{'1' * 16}-{'a' * 8}-{'c' * 40}.run": "", "other.txt": "1"}.items():
            self.write(self.studio_dir("runs", name), text)
        self.assertEqual(list(store.runs()), [self.KEY])
        good = {"at": f"{'1' * 16}-{'a' * 8}", "status": "ran", "durationMs": 1, "error": None}
        rows: dict[str, Any] = {"good": good, "text": "x", "none": None}
        for key, bad in (("at", 5), ("at", "yesterday"), ("status", "skipped"), ("durationMs", "2"), ("durationMs", True), ("error", 5)):
            rows[f"{key} {bad}"] = {**good, key: bad}
        for key in good:
            rows[f"no {key}"] = {k: v for k, v in good.items() if k != key}
        self.write(self.studio_dir("schedule.json"), json.dumps(rows))
        self.assertEqual(sorted(store.runs()), sorted(["good", self.KEY]))
        for text in ("[]", "{bad", "[" * 100_000, "\xff"):
            self.write(self.studio_dir("schedule.json"), text)
            self.assertEqual(list(store.runs()), [self.KEY])
        store.run_ended(store.run_started(self.KEY), "ran", 1, None, [self.KEY])  # (and it is written anew)
        self.assertEqual(store.runs()[self.KEY]["last"]["status"], "ran")

    def test_a_lock_that_is_held_too_long(self) -> None:
        store = self.store()
        run = store.run_started(self.KEY)
        path = self.write(self.studio_dir("schedule.lock"), "")
        fd = os.open(path, os.O_RDWR)
        self.addCleanup(os.close, fd)
        self.assertTrue(_fs.try_lock(fd))
        started = time.monotonic()
        store.run_ended(run, "ran", 1, None, [self.KEY])
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(store.runs(), {})
        self.assertEqual(os.listdir(self.studio_dir("runs")), [])

    def test_a_lock_that_is_held_for_a_moment_is_waited_for(self) -> None:
        store = self.store()
        run = store.run_started(self.KEY)
        fd = os.open(self.write(self.studio_dir("schedule.lock"), ""), os.O_RDWR)
        self.addCleanup(os.close, fd)
        self.assertTrue(_fs.try_lock(fd))
        given_back = threading.Timer(0.2, _fs.unlock, [fd])  # (as on a busy computer)
        given_back.start()
        store.run_ended(run, "ran", 1, None, [self.KEY])
        given_back.join()
        self.assertEqual(store.runs()[self.KEY]["last"]["status"], "ran")

    def test_where_nothing_can_be_written(self) -> None:
        self.write(".lyn-cache/studio", "a file, not a folder")
        store = ActivityStore(os.path.join(self.root, ".lyn-cache"))
        store.renew()
        self.assertIsNone(store.run_started(self.KEY))
        store.run_ended(None, "ran", 1, None, [])
        store.run_lost(None)
        self.assertEqual((store.runs(), store.mails()), ({}, {}))
        os.remove(self.studio_dir())
        store.renew()
        self.assertTrue(os.path.isfile(self.studio_dir("on.json")))
        with patch.object(activity_store, "try_lock", lambda fd: False):  # (a file system without locks)
            self.assertIsNone(store.run_started(self.KEY))
        self.assertEqual(os.listdir(self.studio_dir("runs")), [])
        run = store.run_started(self.KEY)
        with patch.object(activity_store.os, "open", side_effect=PermissionError):
            store._marks()
            store.run_ended(run, "ran", 1, None, [self.KEY])
        self.assertEqual(store.runs(), {})

    @unittest.skipUnless(os.path.isdir("/dev/fd"), "no list of open files")
    def test_no_file_stays_open(self) -> None:
        store = self.store()
        before = len(os.listdir("/dev/fd"))
        for _ in range(3):
            going = store.run_started("b" * 40)
            store.run_lost(store.run_started("c" * 40))
            store.run_ended(store.run_started(self.KEY), "ran", 1, None, [self.KEY])
            store.runs()
            store.run_ended(going, "ran", 1, None, [self.KEY])
            with patch.object(activity_store, "try_lock", lambda fd, shared=False: False):
                store.run_started(self.KEY)
        self.assertEqual(len(os.listdir("/dev/fd")), before)

    def test_two_readers_at_once(self) -> None:
        """Each only asks whether the run's process has the lock: neither takes the other for it."""
        store = self.store()
        run = store.run_started(self.KEY)
        store.run_lost(run)
        with open(run.file, "rb+") as reader:
            self.assertTrue(_fs.try_lock(reader.fileno(), shared=True))
            self.assertFalse(store.runs()[self.KEY]["running"])

    def test_tasks_keep_their_key(self) -> None:
        Schedule.cron("a", "* * * * *", lambda: None)
        Schedule.cron("b", "* * * * *", lambda: None)
        first, second = ActivityStore.task_keys(Schedule.tasks())
        Schedule.tasks().insert(0, Schedule.tasks()[1])
        keys = ActivityStore.task_keys(Schedule.tasks())
        self.assertEqual((keys[0], keys[1]), (second, first))
        self.assertNotIn(keys[2], (first, second))

    def test_the_scheduler_in_another_process(self) -> None:
        self.write("lyn.json", '{"bootstrap": "app/bootstrap.py"}')
        self.write("app/bootstrap.py", TASKS)
        self.write("go", "")
        self.store()
        env = {**os.environ, "PYTHONPATH": os.path.dirname(HERE)}
        code = "from lyn import Schedule, Cache\nSchedule._tasks = [t for t in Schedule._tasks if t.name in ('silent', 'time', 'sends')]\n"
        self.write("app/bootstrap.py", TASKS + code)
        done = subprocess.run([sys.executable, "-m", "lyn", "schedule:run", self.root], capture_output=True, text=True, env=env, timeout=60)
        self.assertIn("Ran scheduled task(s): time, sends", done.stdout, done.stderr)
        st = Studio(self.app({"bootstrap": "app/bootstrap.py"}))
        self.assertEqual([(t["name"], t["lastRun"] and t["lastRun"]["status"]) for t in st.get("schedules")["tasks"]], [("silent", "failed"), ("time", "ran"), ("sends", "ran")])
        self.assertEqual([m["subject"] for m in st.get("mail")["messages"]], ["From a task"])


class MailTest(ActivityCase):
    def setUp(self) -> None:
        super().setUp()
        self.st = self.keeping(self.app())
        self.cli_env = {**os.environ, "PYTHONPATH": os.path.dirname(HERE)}

    def listed(self) -> list[dict[str, Any]]:
        return self.fits("mail", self.st.get("mail"))["messages"]

    def shown(self, id: str) -> dict[str, Any]:
        return self.fits("mail/message", self.st.get(f"mail/message?id={id}"))

    def test_one_mail(self) -> None:
        self.assertEqual(self.st.get("mail"), {"scope": "shared", "messages": []})
        Mail.deliver(to=[Mail.address("Ann, É", "ann@example.com"), "bob@example.com"], subject="Sign in", html="<p>é</p>", text="é", from_addr="Shop <shop@example.com>",
                     headers={"Reply-To": "help@example.com", "Cc": "Cy <c@example.com>, d@example.com", "Bcc": "e@example.com", "X-Kind": "login"})  # fmt: skip
        (row,) = self.listed()
        self.assertEqual({k: v for k, v in row.items() if k not in ("id", "sentAt")}, {"to": ["Ann, É <ann@example.com>", "bob@example.com"], "recipients": 5, "subject": "Sign in", "transport": "memory", "status": "logged", "error": None})
        self.assertLess(abs(row["sentAt"] - time.time()), 5)
        mail = self.shown(row["id"])
        self.assertEqual({k: v for k, v in mail.items() if k not in row}, {
            "from": "Shop <shop@example.com>", "replyTo": "help@example.com", "cc": ["Cy <c@example.com>", "d@example.com"], "bcc": ["e@example.com"], "text": "é", "html": "<p>é</p>",
            "cut": False, "headers": [{"name": "X-Kind", "value": "login"}], "attachments": []})  # fmt: skip
        self.assertEqual(self.st.post("mail/clear"), (200, {"ok": True}))
        self.assertEqual((self.listed(), len(Mail.sent())), ([], 1))

    def test_ids_are_never_paths(self) -> None:
        Mail.deliver(to="a@example.com", subject="x", text="y")
        self.write(".env", '{"sentAt": 1}')
        for wanted in ("../../../.env", "..%2f..%2f.env", self.listed()[0]["id"] + ".json", "nope", "%00"):
            res = self.st.ask("GET", f"mail/message?id={wanted}")
            self.assertEqual((res.status, data(res)["error"]), (404, "This mail is no longer kept"))
        for query in ("", "?id=", "?id=%20"):
            res = self.st.ask("GET", f"mail/message{query}")
            self.assertEqual((res.status, data(res)["error"]), (400, "An id is required"))

    def test_transports(self) -> None:
        class Own:
            def deliver(self, msg: Any) -> bool:
                return False

        class Failing(Mail.SmtpDriver):
            def deliver(self, msg: Any) -> bool:
                raise ConnectionError(f"no answer from {SECRET_ADDRESS.replace('redis', 'smtp')}, password='S3cr/et@1'" + "x" * 2_000_000)

        class Quiet:
            def deliver(self, msg: Any) -> bool:
                raise RuntimeError

        from io import StringIO

        for drv, kept in ((Mail.LogDriver(StringIO()), ("log", "logged", None)), (Mail.ArrayDriver(), ("memory", "logged", None)), (Own(), ("Own", "failed", "The mail wasn't sent")), (Quiet(), ("Quiet", "failed", "The mail wasn't sent"))):
            Mail.use(drv)
            try:
                Mail.deliver(to="a@example.com", subject="x", text="y")
            except RuntimeError:
                pass
            row = self.listed()[0]
            self.assertEqual((row["transport"], row["status"], row["error"]), kept)
        Mail.use(Failing())
        with self.assertRaisesRegex(ConnectionError, "S3cr/et@1"):  # (the app gets its error as it is)
            Mail.deliver(to="a@example.com", subject="x", text="y")
        error = self.listed()[0]["error"]
        self.assertTrue(error.startswith("no answer from smtp://••••••••@cache.internal:6379/0, password=••••••••"), error[:200])
        self.assertEqual((len(error), error[-1]), (1001, "…"))
        self.assertNotIn("S3cr", json.dumps(self.st.get("mail")))
        drivers = [Mail.HttpApiDriver(provider="postmark", api_key="k"), Mail.SmtpDriver(host="h")]
        self.assertEqual([Mail._transport(d) for d in drivers], ["postmark", "smtp"])

    def test_the_headers_of_the_mail_that_went_out(self) -> None:
        sent: list[str] = []

        class Server:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                pass

            def quit(self) -> None:
                pass

            close = quit

            def send_message(self, em: Any) -> None:
                sent.append(em.as_string())

        Mail.use(Mail.SmtpDriver())
        with patch("lyn.mail.smtplib.SMTP", Server):
            Mail.deliver(to="Ann <a@example.com>", subject="Grüße", html="<p>x</p>", text="x", headers={"X-Name": "Zoë"})
        mail = self.shown(self.listed()[0]["id"])
        self.assertEqual((mail["transport"], mail["status"], mail["subject"]), ("smtp", "sent", "Grüße"))
        there = message_from_string(sent[0])
        self.assertEqual({h["name"] for h in mail["headers"]}, {"X-Name", "MIME-Version", "Content-Type"})
        self.assertEqual(next(h["value"] for h in mail["headers"] if h["name"] == "X-Name"), "Zoë")
        self.assertTrue(there["X-Name"].startswith("=?utf-8?"))

    def test_the_limits(self) -> None:
        for i in range(60):
            Mail.deliver(to="a@example.com", subject=f"n{i}", text="x")
        self.assertEqual([m["subject"] for m in self.listed()], [f"n{i}" for i in range(59, 9, -1)])
        self.assertEqual(len(os.listdir(self.studio_dir("mail"))), 50)
        Mail.deliver(to=[f"a{i}@example.com" for i in range(150)], subject="s" * 1500, html="é" * 150 * 1024, text="t" * 256 * 1024, headers={f"X-{i}": "v" * 1200 for i in range(120)})
        mail = self.shown(self.listed()[0]["id"])
        self.assertEqual((len(mail["to"]), mail["recipients"], len(mail["subject"]), len(mail["headers"]), len(mail["headers"][0]["value"])), (100, 150, 1001, 100, 1001))
        self.assertEqual((len(mail["html"].encode("utf-8")), mail["html"][-2:], len(mail["text"]), mail["cut"]), (256 * 1024 + 3, "é…", 256 * 1024, True))
        for _ in range(40):
            Mail.deliver(to="a@example.com", subject="big", html="x" * 256 * 1024)
        sizes = [os.path.getsize(self.studio_dir("mail", f)) for f in os.listdir(self.studio_dir("mail"))]
        self.assertTrue(7 * 2**20 < sum(sizes) <= 8 * 2**20, sum(sizes))
        self.assertTrue(all(m["subject"] == "big" for m in self.listed()))

    def test_too_old(self) -> None:
        with patch.object(activity_store.time, "time", lambda now=time.time() - 86_500: now):
            ActivityStore._keep_in.renew()
            Mail.deliver(to="a@example.com", subject="old", text="x")
            self.assertEqual(len(ActivityStore._keep_in.mails()), 1)
        ActivityStore._keep_in.renew()
        self.assertEqual((self.listed(), os.listdir(self.studio_dir("mail"))), ([], []))

    def test_only_this_account_can_read_them(self) -> None:
        Mail.deliver(to="a@example.com", subject="x", text="y")
        for folder, _dirs, files in os.walk(self.studio_dir()):
            self.assertEqual(stat.S_IMODE(os.stat(folder).st_mode), 0o700)
            for name in files:
                self.assertEqual(stat.S_IMODE(os.stat(os.path.join(folder, name)).st_mode), 0o600, name)
        # A folder that others can read is closed first, and one that isn't ours isn't used
        os.chmod(self.studio_dir("mail"), 0o755)
        Mail.deliver(to="a@example.com", subject="x", text="y")
        self.assertEqual((stat.S_IMODE(os.stat(self.studio_dir("mail")).st_mode), len(self.listed())), (0o700, 2))
        os.rename(self.studio_dir("mail"), self.studio_dir("mail2"))
        os.symlink(self.studio_dir("mail2"), self.studio_dir("mail"))
        os.chmod(self.studio_dir("mail2"), 0o755)
        Mail.deliver(to="a@example.com", subject="x", text="y")
        self.assertEqual((len(os.listdir(self.studio_dir("mail2"))), stat.S_IMODE(os.stat(self.studio_dir("mail2")).st_mode)), (2, 0o755))

    def test_what_is_never_kept(self) -> None:
        def send() -> None:
            Mail.deliver(to="a@example.com", subject="x", text="y")

        def kept() -> int:
            folder = self.studio_dir("mail")
            return len(os.listdir(folder)) if os.path.isdir(folder) else 0

        send()
        self.assertEqual(kept(), 1)
        for name in ("LYN_ENV", "APP_ENV"):
            with patch.dict(os.environ, {name: "production"}):
                send()
                ActivityStore._keep_in.renew()
        with patch.object(activity_store.socket, "gethostname", lambda: "another-machine"):
            send()
        self.assertEqual(kept(), 1)  # (and nothing deleted)
        Mail.fake()
        send()
        self.assertEqual((kept(), len(Mail.sent())), (1, 1))
        Mail.use(Mail.ArrayDriver())
        with self.assertRaises(ValueError):
            Mail.deliver(to="not an address", subject="x")
        self.assertEqual(kept(), 1)
        for on in ("{bad", "[]", "{}", '{"machine": "x", "until": "soon"}', '{"machine": "x", "until": true}'):
            self.write(self.studio_dir("on.json"), on)
            send()
            self.assertEqual(kept(), 1)
        self.write(self.studio_dir("on.json"), json.dumps({"machine": "another-machine", "until": int(time.time()) - 1}))
        send()
        self.assertEqual(kept(), 0)  # nobody looks at them any more
        os.remove(self.studio_dir("on.json"))
        send()
        self.assertEqual(kept(), 0)

    def test_when_the_store_is_there(self) -> None:
        store, on = ActivityStore._keep_in, self.studio_dir("on.json")
        self.assertIs(ActivityStore.keeping(), store)
        os.chmod(self.studio_dir(), 0o755)
        self.assertIsNone(ActivityStore.keeping(), "others can look into it")
        os.chmod(self.studio_dir(), 0o700)
        soon = int(time.time()) + 86_400
        for held, kept in (({"until": soon - 90_000}, None), ({"until": soon}, store), ({"until": soon, "machine": "another-machine"}, None)):
            self.write(on, json.dumps({"machine": socket.gethostname(), **held}))
            self.assertIs(ActivityStore.keeping(), kept, held)
        # A folder that came from another machine a moment ago, or with a file that means nothing, is taken up at once
        for held in ({"machine": "another-machine", "until": soon}, {"machine": socket.gethostname(), "until": "soon"}, {"machine": socket.gethostname(), "until": None}):
            self.write(on, json.dumps(held))
            store.renew()
            self.assertIs(ActivityStore.keeping(), store, held)
        for name in ("LYN_ENV", "APP_ENV"):
            os.remove(on)
            with patch.dict(os.environ, {name: "production"}):
                store.renew()
            self.assertFalse(os.path.exists(on), name)
            store.renew()

    def test_a_mail_with_one_kind_of_body(self) -> None:
        Mail.deliver(to="a@example.com", subject="x", html="<p>x</p>")
        self.assertIsNone(self.shown(self.listed()[0]["id"])["text"])
        Mail.deliver(to="a@example.com", subject="x", text="y")
        self.assertIsNone(self.shown(self.listed()[0]["id"])["html"])

    def test_studio_keeps_it_going(self) -> None:
        def until() -> int:
            return json.loads(self.read(self.studio_dir("on.json")))["until"]

        first = until()
        self.assertLess(abs(first - time.time() - 86_400), 5)
        stamp = os.stat(self.studio_dir("on.json")).st_mtime_ns
        self.st.get("mail")
        self.assertEqual(os.stat(self.studio_dir("on.json")).st_mtime_ns, stamp)
        self.write(self.studio_dir("on.json"), json.dumps({"machine": socket.gethostname(), "until": first - 3600}))
        self.assertEqual(call(self.st.app, "GET", "/_lyn/studio", peer="203.0.113.7").status, 404)
        self.assertEqual(until(), first - 3600)  # a stranger's request doesn't
        self.assertEqual(call(self.st.app, "GET", "/_lyn/studio").status, 200)
        self.assertGreaterEqual(until(), first)

    def test_the_mail_goes_out_when_it_can_not_be_kept(self) -> None:
        os.mkdir(self.studio_dir("mail"), 0o500)
        self.addCleanup(os.chmod, self.studio_dir("mail"), 0o700)
        Mail.deliver(to="a@example.com", subject="x", text="y")
        self.assertEqual(len(Mail.sent()), 1)
        os.chmod(self.studio_dir("mail"), 0o700)
        with patch.object(activity_store.os, "replace", side_effect=OSError("full")):
            Mail.deliver(to="a@example.com", subject="x", text="y")
        self.assertEqual(os.listdir(self.studio_dir("mail")), [])
        with patch.object(ActivityStore, "_folder", side_effect=RuntimeError):
            Mail.deliver(to="a@example.com", subject="x", text="y")
        self.assertEqual((len(Mail.sent()), self.listed()), (3, []))
        with patch.object(activity_store, "is_private", lambda path: path.endswith("studio")):
            self.assertIsNone(ActivityStore._keep_in._folder("mail"))

    def test_files_that_mean_nothing(self) -> None:
        Mail.deliver(to="a@example.com", subject="x", text="y")
        good = json.loads(self.read(self.studio_dir("mail", os.listdir(self.studio_dir("mail"))[0])))
        later = f"{int((time.time() + 5) * 1e6):016d}"
        for i, bad in enumerate(({**good, "to": "a"}, {k: v for k, v in good.items() if k != "cut"}, {**good, "html": 5})):
            self.write(self.studio_dir("mail", f"{later}-{i}.json"), json.dumps(bad))
        self.write(self.studio_dir("mail", f"{later}-9.json"), "{half")
        self.write(self.studio_dir("mail", "new.tmp"), "x")
        os.utime(self.write(self.studio_dir("mail", "old.tmp"), "x"), (1, 1))
        self.assertEqual(len(self.listed()), 1)
        self.assertEqual([f for f in os.listdir(self.studio_dir("mail")) if f.endswith(".tmp")], ["new.tmp"])
        self.st.post("mail/clear")
        self.assertEqual(os.listdir(self.studio_dir("mail")), [])
        self.assertEqual((activity_store._size("/no/such"), activity_store._changed("/no/such")), (0, 0.0))
        activity_store._remove("/no/such")

    def test_names_that_can_not_be_read(self) -> None:
        Mail.deliver(to="=?no-such-charset?b?eA==?= <a@example.com>", subject="x\ud800", text="y\udcff")
        (row,) = self.listed()
        self.assertEqual((row["subject"], len(row["to"])), ("x\ufffd", 1))
        self.assertEqual(self.shown(row["id"])["text"], "y\ufffd")

    def test_a_worker_and_a_big_mail_in_little_memory(self) -> None:
        """12 MB that aren't UTF-8: it goes out once, part of it is kept, and the worker goes on with the next job."""
        self.write("app/bootstrap.py", textwrap.dedent("""
            import os
            from lyn import Queue, Mail
            ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            Queue.use_directory(os.path.join(ROOT, "jobs"))

            def big(payload, job):
                text = (b"\\xff" * (12 << 20)).decode("utf-8", "surrogateescape")
                if hasattr(os, "fork"):
                    import resource, sys
                    if sys.platform.startswith("linux"):
                        used = int(open("/proc/self/statm").read().split()[0]) * os.sysconf("SC_PAGE_SIZE")
                        resource.setrlimit(resource.RLIMIT_AS, (used + (20 << 20), resource.RLIM_INFINITY))
                Mail.deliver(to="a@example.com", subject="big", text=text)

            Queue.define("big", big)
        """))
        self.write("lyn.json", '{"bootstrap": "app/bootstrap.py"}')
        Queue.use_directory(os.path.join(self.root, "jobs"))
        Queue.dispatch("big")
        Mail.queue(to="b@example.com", subject="after", text="x")
        done = subprocess.run([sys.executable, "-m", "lyn", "queue:work", self.root, "--once"], capture_output=True, text=True, env=self.cli_env, timeout=60)
        self.assertIn("Processed 2 job(s)", done.stdout, done.stderr)
        self.assertEqual([m["subject"] for m in self.listed()], ["after", "big"])
        mail = self.shown(self.listed()[1]["id"])
        self.assertEqual((mail["cut"], mail["text"][:3]), (True, "\ufffd" * 3))
        self.assertLessEqual(len(mail["text"].encode("utf-8")), 256 * 1024 + 3)
        # A new dev server (each save of the bootstrap file is one) still has them
        self.reset()
        self.assertEqual(len(Studio(self.app()).get("mail")["messages"]), 2)

    def test_a_test_run_keeps_nothing(self) -> None:
        self.assertTrue(in_tests())
        ActivityStore.keep_in(self.root)
        self.assertIsNone(ActivityStore._keep_in)
        main = sys.modules["__main__"]
        for spec, argv, env, wanted in (
            ("unittest.__main__", ["x"], {}, True), ("pytest.__main__", ["x"], {}, True), (None, ["/venv/bin/pytest"], {}, True), (None, ["/venv/bin/py.test"], {}, True),
            (None, ["gunicorn"], {"PYTEST_CURRENT_TEST": "a"}, True), (None, ["-c"], {"PYTEST_XDIST_WORKER": "gw0"}, True), (None, ["manage.py", "test"], {}, True),
            (None, ["manage.py", "runserver"], {}, False), (None, ["/venv/bin/gunicorn"], {}, False), ("lyn.__main__", ["x", "test"], {}, False), ("uvicorn.__main__", ["x"], {}, False), (None, [], {}, False),
        ):  # fmt: skip
            with patch.object(main, "__spec__", None if spec is None else type("Spec", (), {"name": spec})), patch.object(sys, "argv", argv), patch.dict(os.environ, env):
                self.assertEqual(in_tests(), wanted, (spec, argv, env))

    def test_what_lynpy_serve_does_with_the_store(self) -> None:
        with patch.object(activity_store.time, "time", lambda now=time.time() - 90_000: now):
            Mail.deliver(to="a@example.com", subject="old", text="x")
        (old,) = [self.studio_dir("mail", name) for name in os.listdir(self.studio_dir("mail"))]
        os.remove(self.studio_dir("on.json"))
        with patch("lyn.cli.DevServer.start"):
            for options, environ, on in ((["--no-hot"], {}, False), ([], {"APP_ENV": "production"}, False), ([], {}, True)):
                with patch.dict(os.environ, environ):
                    Cli.run(["serve", self.root, *options])
                self.assertEqual((os.path.exists(self.studio_dir("on.json")), os.path.exists(old)), (on, not on), (options, environ))

    def test_which_processes_keep(self) -> None:
        with patch.object(activity_store, "in_tests", lambda: False):
            for start in ("wsgi", "asgi", "django", "queue:work", "schedule:run", "schedule:work", "serve", "handle"):
                ActivityStore.keep_in(None)
                app = self.app()
                if start == "wsgi":
                    app({"REQUEST_METHOD": "GET", "PATH_INFO": "/", "wsgi.url_scheme": "http"}, lambda status, headers: None)
                elif start == "asgi":
                    import asyncio

                    async def receive() -> Any:
                        return {"type": "http.request", "body": b""}

                    async def send(message: Any) -> None:
                        pass

                    asyncio.run(AsgiApp(app)({"type": "http", "method": "GET", "path": "/", "headers": []}, receive, send))
                elif start == "django":
                    DjangoAdapter(app).handle_django_request(type("R", (), {"META": {}, "path": "/", "method": "GET"})())
                elif start == "handle":
                    call(app, "GET", "/")
                elif start in ("schedule:work", "serve"):
                    with patch("lyn.cli.DevServer.start"), patch.object(Schedule, "work"):
                        Cli.run([start, self.root])
                else:
                    Cli.run([start, self.root, *(["--once"] if start == "queue:work" else [])])
                self.assertEqual(ActivityStore._keep_in is not None, start != "handle", start)
            ActivityStore.keep_in(None)
            self.app(hot=False)({"REQUEST_METHOD": "GET", "PATH_INFO": "/", "wsgi.url_scheme": "http"}, lambda status, headers: None)
            self.assertIsNone(ActivityStore._keep_in, "without Studio nobody looks at them")


class LocksTest(DevtoolsCase):
    def test_a_private_temporary_folder(self) -> None:
        with patch.object(_fs.tempfile, "gettempdir", lambda: self.root):
            path = _fs.private_temp("x")
            self.assertEqual((_fs.private_temp("x"), stat.S_IMODE(os.stat(path).st_mode)), (path, 0o700))
            os.chmod(path, 0o777)
            with self.assertRaisesRegex(PermissionError, "another account"):
                _fs.private_temp("x")
        file = self.write("file", "")
        os.chmod(file, 0o600)
        self.assertEqual((_fs.is_private("/no/such"), _fs.is_private(file), _fs.is_private(self.folder())), (False, False, True))
        if hasattr(os, "geteuid"):
            with patch.object(_fs.os, "geteuid", lambda me=os.geteuid(): me + 1):
                self.assertFalse(_fs.is_private(self.folder()), "somebody else's")

    def test_windows_locks(self) -> None:
        """(As its msvcrt has them; no Windows runs these tests.)"""
        asked: list[Any] = []

        class Msvcrt:
            LK_NBLCK, LK_UNLCK = 2, 0

            def locking(self, fd: int, mode: int, count: int) -> None:
                asked.append((os.lseek(fd, 0, os.SEEK_CUR), mode, count))
                if len(asked) > 2:
                    raise OSError("taken")

        with open(self.write("lock", ""), "r+") as fh, patch.object(_fs, "fcntl", None), patch.object(_fs, "msvcrt", Msvcrt()):
            self.assertTrue(_fs.try_lock(fh.fileno()))
            _fs.unlock(fh.fileno())
            self.assertFalse(_fs.try_lock(fh.fileno()))
        self.assertEqual(asked[:2], [(1 << 30, 2, 1), (1 << 30, 0, 1)])

    def test_a_write_that_fails_leaves_the_file_and_nothing_besides(self) -> None:
        path = self.write("kept/x.json", "old")
        for error in (OSError("full"), KeyboardInterrupt()):
            with patch.object(_fs.os, "replace", ActivityRaises(error)), self.assertRaises(type(error)):
                _fs.write_private(path, "new")
            self.assertEqual((os.listdir(os.path.dirname(path)), self.read(path)), (["x.json"], "old"))
        with patch.object(_fs.os, "replace", ActivityRaises(OSError("full"))), patch.object(_fs.os, "remove", ActivityRaises(OSError("gone"))):
            with self.assertRaisesRegex(OSError, "full"):
                _fs.write_private(path, "new")

    @unittest.skipIf(_fs.fcntl is None, "Windows has other locks")
    def test_a_lock_that_can_not_be_had_is_not_kept(self) -> None:
        lock = _fs.FileLock(os.path.join(self.root, "lock"))
        with patch.object(_fs.fcntl, "flock", ActivityRaises(OSError("no locks"))), self.assertRaisesRegex(OSError, "no locks"):
            lock.__enter__()
        with lock:
            pass  # (it would wait for ever)

    def test_a_folder_without_locks_keeps_no_runs(self) -> None:
        store = ActivityStore(self.root)
        with patch.object(activity_store, "try_lock", lambda fd: False):
            self.assertIsNone(store.run_started("a" * 40))
        with patch.object(activity_store.os, "open", ActivityRaises(OSError("full"))):
            self.assertIsNone(store.run_started("a" * 40))
        store.run_ended(None, "ran", 1, None, [])
        self.assertEqual([name for _, _, names in os.walk(self.root) for name in names if name.endswith(".run")], [])


class ActivityRaises:
    """A function that raises, for patch()."""

    def __init__(self, error: BaseException) -> None:
        self.error = error

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        raise self.error


if __name__ == "__main__":
    unittest.main()
