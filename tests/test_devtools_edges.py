"""The small parts under Studio and the Admin Console at their edges: values as JSON, hosts and origins, the demo's rules,
limits, the queue's folder, and commands with nothing to do."""

from __future__ import annotations

import collections
import contextlib
import datetime
import decimal
import io
import json
import os
import sys
import threading
import unittest
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from devtools_base import PASSWORD, DevtoolsCase, Studio, call
from test_devtools_studio import StudioCase
from lyn import App, Auth, Config, Db, Project, Queue
from lyn import studio as studio_module
from lyn.admin_panel import AdminPanel, _LoginLimiter
from lyn.cli import Cli
from lyn.errors import LynError
from lyn.migrations import Migrator
from lyn.queue import QueueManager
from lyn.scaffold import ScaffoldError, parse_fields, sql_migration
from lyn.studio import json_safe
from lyn.ui import _demo_child
from lyn.ui import studio as ui_module

ADMIN = {"x-lyn-admin": "1", "origin": "http://localhost:8080", "sec-fetch-site": "same-origin"}


class ValuesTest(unittest.TestCase):
    def test_every_value_becomes_json(self) -> None:
        deep: Any = "x"
        for _ in range(10):
            deep = [deep]
        for value, shown in (
            (2**53 - 1, 2**53 - 1), (2**53, str(2**53)), (-(2**63), str(-(2**63))), (True, True), (float("nan"), "nan"), (float("-inf"), "-inf"), (1.5, 1.5),
            ("x" * 2000, "x" * 1024 + "…"), (bytearray(b"ab"), "(2 bytes)"), (memoryview(b"abc"), "(3 bytes)"), (decimal.Decimal("1.10"), "1.10"),
            (datetime.date(2026, 12, 22), "2026-12-22"), (datetime.time(1, 2), "01:02:00"), (uuid.UUID(int=0), "00000000-0000-0000-0000-000000000000"),
            ({1: b"x", None: {"a": (1, 2)}}, {"1": "(1 bytes)", "None": {"a": [1, 2]}}), ({5}, [5]), (object(), "object"), (deep, [[[[[[["…"]]]]]]]),
        ):  # fmt: skip
            self.assertEqual(json_safe(value), shown)
            json.dumps(json_safe(value), allow_nan=False)
        self.assertEqual(json_safe(list(range(150)))[99:], [99, "(50 more)"])
        self.assertEqual(json_safe({n: n for n in range(150)})["…"], "(50 more)")

    def test_a_profiled_body_is_cut_too(self) -> None:
        out = studio_module.RequestProfiler._sanitize({"a": {"password": [1]}, **{str(n): n for n in range(150)}})
        self.assertEqual((out["a"], out["…"], len(out)), ({"password": "••••••••"}, "(51 more)", 101))
        found: set[str] = set()
        deep: Any = {"password": "hunter2"}
        for _ in range(10):
            deep = {"a": deep}
        studio_module.RequestProfiler._collect(deep, found)
        self.assertEqual(found, set())  # (what is deeper than is shown isn't looked at)

    def test_no_memory_figure_where_there_is_none(self) -> None:
        with patch.dict(sys.modules, {"resource": None}):
            self.assertIsNone(studio_module._peak_memory_mb())


class HostsTest(StudioCase):
    def test_names_this_machine_has_and_has_not(self) -> None:
        app = self.app()
        for host, there in (
            ("localhost", True), ("LOCALHOST:8080", True), ("127.0.0.1:9", True), ("[::1]:8080", True), ("[::1]", True), ("::1", True),
            ("evil.example", False), ("localhost.evil.example", False), ("127.0.0.1.evil.example", False), ("[]", False), ("[::1", False), (":8080", False),
            ("localhost evil", False),
            ("10.0.0.5", True),  # (nobody can point a domain name's page at an address)
        ):  # fmt: skip
            with self.subTest(host):
                self.assertEqual(call(app, "GET", "/_lyn/studio", {"host": host}).status, 200 if there else 404)

    def test_origins(self) -> None:
        app = self.app()
        for host, origin, ok in (
            ("localhost:8080", "http://localhost:8080", True), ("localhost", "http://localhost", True), ("localhost", "http://localhost:80", True), ("[::1]:8080", "http://[::1]:8080", True), ("[::1]", "http://[::1]", True),
            ("localhost:443", "https://localhost", True), ("localhost:8080", "http://localhost:9090", False), ("localhost:8080", "https://evil.example", False),
            ("localhost:8080", "http://", False), ("localhost:8080", "http://localhost:99999", False), ("localhost:8080", "http://[::1", False), ("localhost:8080", "http://localhost:8080.evil.example", False),
        ):  # fmt: skip
            with self.subTest(f"{host} {origin}"):
                for path, own in (("/_lyn/studio/api/cache/flush", {"x-lyn-studio": "1"}), ("/_lyn/admin/api/logout", {"x-lyn-admin": "1"})):
                    res = call(app, "POST", path, {"host": host, "origin": origin, "sec-fetch-site": "same-origin", **own}, {})
                    self.assertEqual(res.status == 200, ok, f"{path} {res.status} {res.body_string}")
        # "null" (a sandboxed frame): Studio refuses it; the console asks for its own header, which such a page can't add
        for site, path, own, status in (("same-origin", "/_lyn/studio/api/cache/flush", {"x-lyn-studio": "1"}, 404), ("cross-site", "/_lyn/admin/api/logout", {"x-lyn-admin": "1"}, 403), ("cross-site", "/_lyn/admin/api/logout", {}, 403)):
            self.assertEqual(call(app, "POST", path, {"origin": "null", "sec-fetch-site": site, **own}, {}).status, status)


class DemoRulesTest(DevtoolsCase):
    def test_the_hook(self) -> None:
        own, package = self.folder(), os.path.dirname(os.path.abspath(studio_module.__file__))
        outside = self.write("secret", "x")
        hook = _demo_child._confine(own, package)
        writes = (
            ("open", (os.path.join(own, "a"), "w", 0)), ("open", (os.path.join(own, "a").encode(), None, os.O_RDWR | os.O_CREAT)), ("open", (os.path.join(own, "a"), "r+", 0)),
        )  # fmt: skip
        for event, args in (
            ("open", (os.path.join(own, "a"), "r", 0)), ("open", (os.path.join(package, "studio.py"), "r", 0)), ("open", (3, "w", 0)), ("open", (os.devnull, "r", 0)),
            ("os.listdir", (own,)), ("os.scandir", (package,)), ("compile", (None, "x")), ("import", ("json",)),
        ):  # fmt: skip
            hook(event, args)
        for event, args in writes:
            _demo_child._confine(own, package, writes=True)(event, args)  # (only the tests that measure Lyn's code)
        # They keep coverage.py's own files besides, in that folder alone
        measured = os.path.join(own, ".coverage.host.1")
        kept = (("sqlite3.connect", (measured,)), ("os.remove", (measured, -1)), ("os.rename", (measured, measured + "x", -1, -1)))
        for event, args in kept:
            _demo_child._confine(own, package, writes=True)(event, args)
            with self.assertRaises(PermissionError):
                hook(event, args)
        for event, args in (
            ("sqlite3.connect", (os.path.join(own, "x.sqlite"),)), ("sqlite3.connect", (os.path.join(self.root, ".coverage.x"),)), ("os.remove", (os.path.join(own, "a"), -1)),
            ("os.rename", (measured, os.path.join(own, "a"), -1, -1)), ("os.rename", (os.path.join(own, "a"), measured, -1, -1)), ("os.mkdir", (measured, 511, -1)),
        ):  # fmt: skip
            with self.subTest(event, args=args), self.assertRaises(PermissionError):
                _demo_child._confine(own, package, writes=True)(event, args)
        for event, args in (
            *writes,
            ("open", (outside, "r", 0)), ("open", (outside, None, os.O_RDONLY)), ("open", (os.path.join(package, "studio.py"), "a", 0)), ("open", (os.path.join(package, "studio.py"), None, os.O_WRONLY)),
            ("open", (os.path.join(own, "..", os.path.basename(own) + "x"), "r", 0)), ("open", (own + "x", "w", 0)), ("os.listdir", (self.root,)), ("os.scandir", ("/",)), ("os.mkdir", (os.path.join(own, "b"), 511, -1)),
            ("os.rename", (os.path.join(own, "a"), os.path.join(own, "b"), -1, -1)), ("os.remove", (os.path.join(own, "a"), -1)), ("sqlite3.connect", (os.path.join(own, "x.sqlite"),)), ("socket.connect", (None, ("127.0.0.1", 80))), ("socket.getaddrinfo", ("x", 80)),
            ("subprocess.Popen", ("id", [], None, None)), ("os.system", ("id",)), ("os.spawnv", (0, "x")), ("os.fork", ()), ("os.kill", (1, 9)), ("ctypes.dlopen", ("x",)), ("ctypes.dlsym", (None, "x")),
        ):  # fmt: skip
            with self.subTest(event, args=args), self.assertRaises(PermissionError):
                hook(event, args)

    def test_the_limits(self) -> None:
        asked: list[tuple[int, int]] = []

        class Resource:
            RLIMIT_CPU, RLIMIT_FSIZE, RLIMIT_CORE, RLIMIT_AS = 1, 2, 3, 4

            @staticmethod
            def setrlimit(what: int, most: tuple[int, int]) -> None:
                asked.append((what, most[0]))
                if what == 2:
                    raise ValueError("not here")

        for platform, count in (("darwin", 3), ("linux", 4)):
            asked.clear()
            with patch.dict(sys.modules, {"resource": Resource}), patch.object(_demo_child.sys, "platform", platform):  # type: ignore[dict-item]
                _demo_child._limits()
            self.assertEqual(len(asked), count)  # one that can't be set doesn't stop the others
        with patch.dict(sys.modules, {"resource": None}):
            _demo_child._limits()  # Windows


class LimitsTest(DevtoolsCase):
    def test_a_flood_of_addresses_is_forgotten_oldest_first(self) -> None:
        with patch.object(_LoginLimiter, "MAX_KEYS", 4), patch("lyn.admin_panel.time.monotonic", lambda: clock[0]):
            clock = [0.0]
            limiter = _LoginLimiter()
            for n in range(6):
                clock[0] = float(n)
                self.assertEqual(limiter.attempt(f"a{n}", 1, 60)[0], True)
            self.assertLessEqual(len(limiter._buckets), 4)
            self.assertEqual(limiter.attempt("a5", 1, 60)[0], False)
            clock[0] = 100.0
            self.assertEqual(limiter.attempt("new", 1, 60)[0], True)
            self.assertEqual(set(limiter._buckets), {"new"} | {k for k in limiter._buckets if k != "new"})
            for n in range(6):
                limiter.remember(f"k{n}")
            self.assertEqual([limiter.is_known(f"k{n}") for n in range(6)], [False, False, True, True, True, True])

    def test_someone_elses_guesses_do_not_lock_the_owner_out(self) -> None:
        self.users(("Root", "admin"))
        app = self.app()

        def sign_in(password: str, peer: str) -> int:
            return call(app, "POST", "/_lyn/admin/api/login", ADMIN, {"email": "root@x.io", "password": password}, peer=peer).status

        self.assertEqual(sign_in(PASSWORD, "127.0.0.9"), 200)
        for n in range(20):
            self.assertEqual(sign_in("guess", f"127.0.1.{n}"), 401)
        self.assertEqual(sign_in("guess", "127.0.1.99"), 429)
        self.assertEqual(sign_in(PASSWORD, "127.0.0.9"), 200)


class AdminEdgesTest(DevtoolsCase):
    def test_a_password_that_cannot_be_hashed_again(self) -> None:
        self.users(("Root", "admin"))
        app = self.app()
        with patch.object(Auth, "hash_password", side_effect=RuntimeError("read-only database")):
            res = call(app, "POST", "/_lyn/admin/api/login", ADMIN, {"email": "root@x.io", "password": PASSWORD})
        self.assertEqual(res.status, 200)  # signing in matters more
        AdminPanel._rehash_if_needed("users", {"id": None, "password": "x"}, "x", "pbkdf2$1$a$b")

    def test_sessions_that_are_none(self) -> None:
        self.users(("Root", "admin"))
        self.assertIsNone(AdminPanel._db_credential({"id": None}))
        self.assertIsNone(AdminPanel._db_credential({"id": 99}))
        for source in (None, "db", {}, {"kind": "other"}):
            self.assertIsNone(AdminPanel._recheck({"id": 1}, source))
        for token in (None, "", "junk", "a.b.c"):
            self.assertFalse(AdminPanel.revoke_session(token))


class QueueFolderTest(StudioCase):
    def setUp(self) -> None:
        super().setUp()
        self.jobs = self.folder()
        Queue.use_directory(self.jobs)
        Queue.define("mail", lambda payload, job: 1 / 0, max_attempts=1)

    def test_a_forgotten_job_is_gone_for_every_process(self) -> None:
        job = Queue.dispatch("mail")
        Queue.work_next()
        st = self.studio()
        self.assertEqual(st.post("queue/forget", {"id": job})[1]["removed"], 1)
        self.assertEqual([f for f in os.listdir(self.jobs) if f.startswith("job_")], [])
        self.assertEqual(st.get("queue")["failed"], [])

    def test_files_that_are_no_jobs_and_jobs_another_process_removed(self) -> None:
        job = Queue.dispatch("mail")
        for name, text in (("job_a.json", "{broken"), ("job_b.json", '{"id": "job_other"}'), ("job_c.json", "[]"), ("notes.txt", "x")):
            self.write(name, text, self.jobs)
        self.assertEqual([j["jobId"] for j in self.studio().get("queue")["jobs"]], [job])
        other = QueueManager(self.jobs)
        other.work_next()
        other.forget_failed(job)
        self.assertEqual(self.studio().get("queue")["jobs"], [])

    def test_a_folder_that_cannot_be_read_gives_the_lock_back(self) -> None:
        manager = Queue.manager()
        with patch.object(manager, "_sync", side_effect=OSError("gone")), self.assertRaises(OSError):
            manager.records()
        out: list[Any] = []
        t = threading.Thread(target=lambda: out.append(manager.records()))
        t.start()
        t.join(5)
        self.assertEqual(out, [[]])

    def test_the_worker_tells_of_each_job_and_a_lease_needs_a_running_one(self) -> None:
        job = Queue.dispatch("mail")
        seen: list[Any] = []
        self.assertEqual(Queue.manager().work(stop=lambda: bool(seen), sleep=0, on_job=seen.append), 1)
        self.assertEqual((seen[0]["id"], Queue.manager().extend_lease(job), Queue.manager().extend_lease("none")), (job, False, False))


class CommandsTest(DevtoolsCase):
    def lynpy(self, *args: str, code: int = 0) -> str:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            got = Cli.run(list(args))
        self.assertEqual(got, code, out.getvalue())
        return out.getvalue()

    def test_nothing_to_do_and_names_that_are_none(self) -> None:
        self.app({"pages": "ui/pages", "database": "app.sqlite"})
        self.assertIn("No failed jobs", self.lynpy("queue:failed", self.root))
        self.assertEqual(json.loads(self.lynpy("queue:failed", "--json", self.root)), [])
        self.assertIn("No scheduled tasks", self.lynpy("schedule:list", self.root))
        self.assertIn("everything runs in one process", self.lynpy("split:plan", self.root))
        self.assertIn("letters, digits", self.lynpy("make:migration", "!!!", self.root, code=1))
        self.assertIn("no folder in its name", self.lynpy("make:component", "a/b", self.root, code=1))
        self.lynpy("make:migration", "add color", "--sql", self.root)
        self.assertEqual(len(Migrator.files(os.path.join(self.root, "database", "migrations"))), 1)
        self.write("ui/pages/bad.lynpy", "def Bad(:\n")
        self.assertIn("bad.lynpy:1", self.lynpy("build", self.root, code=1))
        self.assertIn("bad.lynpy:1", self.lynpy("serve", self.root, code=1))
        self.write("lyn.json", '{"pages": false}')
        self.assertIn("no pages folder", self.lynpy("make:page", "x", self.root, code=1))

    def test_the_scheduler_stops_when_asked(self) -> None:
        self.app({})
        with patch.object(Cli, "_stopping", lambda self: contextlib.nullcontext(collections.namedtuple("E", "is_set wait")(lambda: True, lambda s: None))):
            self.assertIn("Scheduler stopped", self.lynpy("schedule:work", self.root))

    def test_another_problem_with_the_socket_is_not_hidden(self) -> None:
        self.app({})
        with patch("lyn.cli.DevServer.start", side_effect=OSError(5, "disk")), self.assertRaises(OSError):
            Cli.run(["serve", self.root])
        with patch("lyn.cli.DevServer.start", side_effect=KeyboardInterrupt):
            self.lynpy("serve", self.root)

    def test_a_migration_without_up(self) -> None:
        folder = self.folder()
        self.write("001_x.py", "x = 1\n", folder)
        with self.assertRaisesRegex(Exception, "needs a function: def up"):
            Migrator.files(folder)
        self.assertEqual(sql_migration(None).count("-- down"), 1)
        self.assertEqual([f.name for f in parse_fields("a:string,,b,")], ["a", "b"])
        with self.assertRaises(ScaffoldError):
            parse_fields("a:string:x")


class RequestEdgesTest(StudioCase):
    def test_middleware_as_studio_names_it(self) -> None:
        app = self.app({"middleware": ["tag"], "bootstrap": "app/bootstrap.py"}, files={
            "app/bootstrap.py": "from lyn import Auth, Middleware\n\nMiddleware.define('tag', lambda request, next: next(request))\n\n\ndef timing(request, next):\n    return next(request)\n\n\napp.use(timing)\napp.use(Auth.cors_middleware(origin='https://a.example'))\n",
            "ui/pages/index.lynpy": "from lyn import auth\n\n\n@auth('admin')\ndef wipe(n: int):\n    return n\n\n\ndef Index():\n    n = state(0)\n\n    def go(e):\n        n = wipe(1)\n\n    return <button onClick={go}>{n}</button>\n"})  # fmt: skip
        out = Studio(app).get("middlewares")
        self.assertEqual((out["global"][0], out["global"][1]), ('lyn.json "middleware": tag', "timing"))
        self.assertIn("cors_middleware", out["global"][2])
        self.assertEqual([r for r in out["routes"] if r["kind"] == "rpc"], [{"kind": "rpc", "method": "RPC", "target": "wipe()", "symbol": "wipe", "middlewares": ["@auth('admin')"], "protected": True}])

    def test_a_bootstrap_file_that_fails(self) -> None:
        self.write("app/bootstrap.py", "raise RuntimeError('no database today')\n")
        app = App(Project(Config.load_file(self.app({}, hot=False).project.config.root))).hot()
        app.project.config.bootstrap = "app/bootstrap.py"
        res = call(app, "GET", "/")
        self.assertEqual((res.status, "no database today" in res.body_string), (500, True))
        self.assertEqual(res.headers["x-content-type-options"], "nosniff")

    def test_the_profiler_never_costs_a_request(self) -> None:
        app = self.app()
        with patch.object(app._profiler, "record_request", side_effect=RuntimeError("bug")):
            self.assertEqual(call(app, "GET", "/").status, 200)
        with patch.object(Auth, "user", side_effect=RuntimeError("no database")):
            self.assertEqual(call(app, "GET", "/nope").status, 404)
        self.assertIsNone(Studio(app).get("profiler")["entries"][0]["context"]["user"])

    def test_a_middleware_that_returns_something_else(self) -> None:
        app = self.app()
        app.use(lambda request, next: "text")
        res = call(app, "GET", "/")
        self.assertEqual((res.status, "must return next_fn(req) or a Response, got str" in res.body_string), (500, True))

    def test_impersonation_needs_a_request(self) -> None:
        self.users(("Root", "admin"))
        with self.assertRaisesRegex(LynError, "while a request is handled"):
            Auth.impersonate(1)
        with self.assertRaises(ValueError):
            Auth.configure(session_cookie="a b;c")

    def test_accounts_that_cannot_be_read(self) -> None:
        Db.connect(":memory:").execute("CREATE TABLE users (name TEXT)")
        st = self.studio()
        with patch.object(Auth, "impersonatable_accounts", side_effect=RuntimeError("x")):
            self.assertEqual(st.get("impersonation")["accounts"], [])

    def test_hsts(self) -> None:
        for value, header in ((True, "max-age=31536000"), ("max-age=60", "max-age=60"), (False, None), (None, None)):
            self.write("lyn.json", json.dumps({"hsts": value}))
            self.assertEqual(Config.load_file(self.root).hsts_value(), header)


class SilentError(Exception):
    """One that says nothing."""


class WhatIsLeftTest(DevtoolsCase):
    def test_the_overview_of_an_app_that_can_not_start(self) -> None:
        app = self.app()
        with patch.object(app.project, "boot", side_effect=RuntimeError("no database")):
            res = call(app, "GET", "/_lyn/studio/api/overview", {"x-lyn-studio": "1"})
        self.assertEqual((res.status, json.loads(res.body_string)["error"]), (500, "no database"))

    def test_the_files_with_problems_come_first(self) -> None:
        bad = "def Page():\n    return <p>\n"
        app = self.app(files={"ui/pages/a.lynpy": "def A():\n    return <p>a</p>\n"})
        for name in ("z", "m"):
            self.write(f"ui/pages/{name}.lynpy", bad)
        shown = json.loads(call(app, "GET", "/_lyn/studio/api/diagnostics", {"x-lyn-studio": "1"}).body_string)
        self.assertEqual([(c["file"], c["errors"] > 0) for c in shown["checked"]], [("ui/pages/m.lynpy", True), ("ui/pages/z.lynpy", True), ("ui/pages/a.lynpy", False), ("ui/pages/index.lynpy", False)])

    def test_an_error_without_a_message(self) -> None:
        st = Studio(self.app())
        with patch.object(Queue, "manager", side_effect=SilentError()):
            res = st.ask("GET", "queue")
        self.assertEqual((res.status, json.loads(res.body_string)["error"]), (500, "SilentError"))
        with patch("lyn.studio_api.LiveHub.listing", side_effect=SilentError()):
            self.assertEqual(st.get("live")["error"], "SilentError")

    def test_a_queue_whose_database_nobody_named(self) -> None:
        st = Studio(self.app())
        Queue.use_database("jobs")
        self.assertEqual(st.get("queue"), {"connected": False, "initialized": False, "stats": None, "jobs": [], "failed": [], "progress": []})

    def test_a_host_the_console_does_not_answer_to(self) -> None:
        app = self.app()
        for host, shown in (("shop.example:8080", "shop.example"), ("a b", "a b")):
            res = call(app, "GET", "/_lyn/admin/api/schema", {**ADMIN, "host": host})
            self.assertIn(f"does not answer to Host '{shown}'", json.loads(res.body_string)["error"])

    def test_a_job_that_said_nothing_yet(self) -> None:
        st = Studio(self.app())
        Queue.define("mail", lambda payload, job: None)
        Queue.dispatch("mail", {})
        shown = st.get("queue")
        self.assertIsNone(shown["jobs"][0]["lastError"])
        self.assertEqual((shown["progress"][0]["message"], shown["progress"][0]["error"]), ("Queued", None))

    def test_a_function_the_console_finds_twice_is_listed_once(self) -> None:
        self.app(files={
            "ui/pages/index.lynpy": "from lyn import route\n\n\n@route('/api/pay', methods=['POST'])\ndef pay(cents: int):\n    return cents\n\n\n"
            "def Index():\n    return <button onClick={lambda: pay(1)}>Pay</button>\n",
        })  # fmt: skip
        project = App.from_config(self.root).project
        found = AdminPanel(project, include_all=True).discover()["items"]
        self.assertEqual([i["id"] for i in found], ["endpoint:POST:/api/pay"])
        self.assertFalse(AdminPanel._is_console_admin(None))

    def test_a_demo_process_that_is_gone_already(self) -> None:
        with patch.object(ui_module.os, "killpg", side_effect=ProcessLookupError()) as asked:
            ui_module._kill_group(SimpleNamespace(pid=1 << 30, kill=lambda: None))
        asked.assert_called_once()


if __name__ == "__main__":
    unittest.main()
