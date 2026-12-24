"""What Studio and the Admin Console say when the database is down: that it is, never "there is nothing" and never "come in"."""

from __future__ import annotations

import html
import os
import sqlite3
import unittest
from typing import Any
from unittest.mock import patch

from devtools_base import PASSWORD, DevtoolsCase, Studio, call, cookies, data
from lyn import Auth, Db
from lyn.admin_panel import AdminPanel
from lyn.db import Connection
from lyn.errors import RateLimitError
from lyn.permissions import Permissions

ADMIN = {"x-lyn-admin": "1", "origin": "http://localhost:8080", "sec-fetch-site": "same-origin"}
PAGE = {"accept": "text/html"}
REAL = {name: getattr(Connection, name) for name in ("query", "query_one") if hasattr(Connection, name)}
SAID = "can't connect to postgres://app:S3cret@db.internal/shop"


def down() -> Any:
    raise ConnectionError(SAID)


class StudioTest(DevtoolsCase):
    def test_the_overview_is_always_answered(self) -> None:
        os.mkdir(os.path.join(self.root, "folder.sqlite"))
        self.write("text.sqlite", "this is no database, and it is longer than the hundred bytes of the header of one: " + "x" * 200)
        self.write("app.sqlite", "")
        for what, connect, wanted in (
            ("none", lambda: None, (False, None, 0)),
            ("a factory that raises", lambda: Db.register(down), (False, None, 0)),
            ("the driver as registered", lambda: Db.register(down, dialect="postgresql"), (False, "postgres", 0)),
            ("a file that is no database", lambda: Db.connect(os.path.join(self.root, "text.sqlite")), (False, "sqlite", 0)),
            ("a folder of that name", lambda: Db.connect(os.path.join(self.root, "folder.sqlite")), (False, "sqlite", 0)),
            ("an empty file", lambda: Db.connect(os.path.join(self.root, "app.sqlite")), (True, "sqlite", 0)),
        ):
            with self.subTest(what):
                self.reset()
                connect()
                res = Studio(self.app()).ask("GET", "overview")
                self.assertEqual(res.status, 200, res.body_string)
                out = data(res)
                self.assertEqual((out["dbConnected"], out["dbDriver"], out["tablesCount"]), wanted)
                self.assertNotIn("S3cret", res.body_string)

    def test_lists_say_why_they_are_empty(self) -> None:
        Db.register(down)
        st = Studio(self.app())
        for action in ("impersonation", "db/tables", "migrations"):
            with self.subTest(action):
                res = st.ask("GET", action)
                self.assertEqual((res.status, data(res)["error"]), (500, "can't connect to postgres://••••••••@db.internal/shop"))

    def test_roles_that_can_not_be_read_give_nobody_a_permission(self) -> None:
        """A page goes on without them; what shows or changes them says what is wrong."""
        user = {"id": 1, "permissions": ["own.key"]}
        Db.register(down)
        self.assertEqual((Permissions.has_tables(), Permissions.is_active(), Permissions.allowed("a.b", user), Permissions.allowed("own.key", user)), (False, False, False, True))
        for ask in (Permissions.list_roles, Permissions.list_user_groups, Permissions.ensure_tables, lambda: Auth.account(1), Auth.impersonatable_accounts):
            with self.assertRaises(ConnectionError):
                ask()


class ConsoleTest(DevtoolsCase):
    CLOSED = "The database can't be reached, so Lyn can't check whether this console asks for a sign-in."

    def closed(self, res: Any, api: bool) -> None:
        """The reason without a word of the driver's, which the log has."""
        self.assertEqual(res.status, 503 if api else 403, res.body_string)
        self.assertEqual(res.headers["cache-control"], "no-store")
        self.assertIn(self.CLOSED, html.unescape(res.body_string))
        for word in ("connect to", "db.internal", "S3cret", "ConnectionError"):
            self.assertNotIn(word, res.body_string)
        if api:
            self.assertEqual((list(data(res)), data(res)["ok"]), (["ok", "error"], False))

    def test_nobody_gets_in(self) -> None:
        """Whether there are accounts to sign in with isn't known: that is no reason to open without a sign-in."""
        Db.register(down)
        app = self.app()
        body = {"email": "root@x.io", "password": PASSWORD}
        for method, path, headers, sent in (
            ("GET", "/_lyn/admin", PAGE, None), ("GET", "/_lyn/admin/login", PAGE, None), ("GET", "/_lyn/admin/api/schema", ADMIN, None), ("GET", "/_lyn/admin/api/rbac", ADMIN, None),
            ("POST", "/_lyn/admin/api/login", ADMIN, body), ("POST", "/_lyn/admin/api/dev-login", ADMIN, {"id": 1}), ("POST", "/_lyn/admin/api/invoke", ADMIN, {"id": "x"}),
        ):  # fmt: skip
            with self.subTest(path):
                with self.assertLogs("lyn", "ERROR") as logged:
                    self.closed(call(app, method, path, headers, sent), "/api/" in path)
                self.assertIn("ConnectionError: can't connect", logged.output[0])
        errors = {e["error"] for e in Studio(app).get("profiler")["entries"]}
        self.assertEqual({e.partition(" (")[0] for e in errors}, {"ConnectionError: can't connect to postgres://••••••••@db.internal/shop"})
        self.assertEqual(call(app, "HEAD", "/_lyn/admin", PAGE).status, 403)
        self.closed(call(app, "GET", "/_lyn/admin", {"accept": "application/json"}), True)

    def test_somebody_elsewhere_is_not_told_why(self) -> None:
        Db.register(down)
        with patch.dict(os.environ, {"LYN_ADMIN_HOSTS": "console.example"}):
            app = self.app()
            app.admin(ability="admin")
            body = {"email": "root@x.io", "password": PASSWORD}
            res = call(app, "POST", "/_lyn/admin/api/login", {**ADMIN, "host": "console.example", "origin": "http://console.example"}, body, peer="192.0.2.7")
        self.closed(res, True)

    def test_other_errors_keep_their_own_answer(self) -> None:
        """Not each error on the way to an account says that the database is away."""
        app = self.app()
        app.admin(ability="admin")
        with patch.object(Auth, "user_from_request", side_effect=RateLimitError("Slow down", 7)):
            res = call(app, "GET", "/_lyn/admin/api/schema", ADMIN)
        self.assertEqual((res.status, data(res)["error"]), (429, "Slow down"))

        def resolver(request: Any) -> Any:
            raise KeyError("a mistake of the app")

        app.project.config.auth_resolver = resolver
        for path, headers in (("/_lyn/admin", PAGE), ("/_lyn/admin/api/schema", ADMIN)):
            res = call(app, "GET", path, headers)
            self.assertEqual(res.status, 500)
            self.assertIn("a mistake of the app", res.body_string)

    def test_a_driver_whose_connection_ended(self) -> None:
        native = sqlite3.connect(":memory:", check_same_thread=False)
        native.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, email TEXT, password TEXT, role TEXT)")
        Db.connect(native=native)
        app = self.app()
        self.assertEqual(call(app, "GET", "/_lyn/admin/api/schema", ADMIN).status, 401)
        native.close()
        self.closed(call(app, "GET", "/_lyn/admin/api/schema", ADMIN), True)

    def test_a_session_whose_account_can_not_be_read(self) -> None:
        """Not `signed out`, and not `no administrator`: with a sign-in that is always asked for, with an ability, and in the
        app's own session."""
        app = self.app()
        self.users(("Root", "admin"))
        res = call(app, "POST", "/_lyn/admin/api/login", ADMIN, {"email": "root@x.io", "password": PASSWORD})
        cookie = cookies(res)
        self.assertEqual(call(app, "GET", "/_lyn/admin/api/schema", {**ADMIN, "cookie": cookie}).status, 200)
        own = f"{Auth.session_cookie_name()}={Auth.encode_session({'id': 1, '_ref': 1})}"
        for options, sent in (({}, cookie), ({"require_login": True}, cookie), ({"ability": "admin"}, cookie), ({"ability": "admin"}, own)):
            with self.subTest(options, own=sent is own):
                app.admin(**options)
                Db.register(down)
                Auth.clear_cache()
                self.closed(call(app, "GET", "/_lyn/admin/api/schema", {**ADMIN, "cookie": sent}), True)
                self.closed(call(app, "GET", "/_lyn/admin", {**PAGE, "cookie": sent}), False)

    def test_a_database_that_goes_away_during_the_sign_in(self) -> None:
        app = self.app()
        self.users(("Root", "admin"))
        cookie = cookies(call(app, "POST", "/_lyn/admin/api/login", ADMIN, {"email": "root@x.io", "password": PASSWORD}))
        for method, path, sent, more, wanted in (
            ("POST", "login", {"email": "root@x.io", "password": PASSWORD}, {}, 5), ("POST", "login", {"email": "root@x.io", "password": "wrong"}, {}, 3),
            ("POST", "dev-login", {"id": 1}, {}, 3), ("GET", "schema", None, {"cookie": cookie}, 2),
        ):  # fmt: skip
            # It answers a few questions, and none after them: one more each time, until the answer is there
            for answered in range(50):
                asked = 0

                def ask(real: Any, *args: Any) -> Any:
                    nonlocal asked
                    asked += 1
                    if asked > answered:
                        raise ConnectionError(SAID)
                    return real(*args)

                with patch.object(Connection, "query", lambda *a: ask(REAL["query"], *a)), patch.object(Connection, "query_one", lambda *a: ask(REAL["query_one"], *a)):
                    AdminPanel.reset_login_limiter()
                    Auth.clear_cache()
                    res = call(app, method, f"/_lyn/admin/api/{path}", {**ADMIN, **more}, sent)
                if asked <= answered:
                    break
                with self.subTest(path, answered=answered):
                    if res.status not in (200, 401):  # (what comes after the decision, such as a count of the roles, may fail)
                        self.closed(res, True)
            self.assertGreaterEqual(answered, wanted, path)

    def test_a_console_that_asks_for_no_sign_in_goes_on(self) -> None:
        tool = 'from lyn import admin, auth\n\n\n@admin(title="Ping")\ndef ping():\n    return "pong"\n\n\n@auth\n@admin(title="Mine")\ndef mine():\n    return "mine"\n'
        app = self.app(files={"ui/tools.lynpy": tool})
        self.users(("Root", "admin"))
        signed_in = cookies(call(app, "POST", "/_lyn/admin/api/login", ADMIN, {"email": "root@x.io", "password": PASSWORD}))
        Db.register(down)
        for options in ({"require_login": False}, {"guard": lambda request: True}):
            for cookie in ("", signed_in):
                with self.subTest(list(options), cookie=bool(cookie)):
                    app.admin(**options)
                    headers = {**ADMIN, "cookie": cookie}
                    res = call(app, "GET", "/_lyn/admin/api/schema", headers)
                    out = data(res)
                    self.assertEqual((res.status, out.get("loggedIn"), out.get("loginAvailable")), (200, False, False), res.body_string)
                    self.assertEqual(out["rbacSummary"], {"permissions": 0, "roles": 0, "groups": 0})
                    self.assertEqual({i["title"] for i in out["items"]}, {"Ping", "Mine"})
                    self.assertEqual(data(call(app, "POST", "/_lyn/admin/api/invoke", headers, {"id": "admin_rpc:ping", "args": {}}))["result"], "pong")
                    self.assertEqual(call(app, "POST", "/_lyn/admin/api/invoke", headers, {"id": "admin_rpc:mine", "args": {}}).status, 401)
                    # What shows the accounts themselves says what is wrong with them
                    res = call(app, "GET", "/_lyn/admin/api/rbac", headers)
                    self.assertEqual((res.status, data(res)["error"]), (500, "can't connect to postgres://••••••••@db.internal/shop"))

    def test_a_sign_in_that_needs_no_database(self) -> None:
        Db.register(down)
        os.environ.update(LYN_ADMIN_EMAIL="ops@x.io", LYN_ADMIN_PASSWORD="a long enough password")
        app = self.app()
        self.assertEqual(call(app, "GET", "/_lyn/admin/login", PAGE).status, 200)
        res = call(app, "POST", "/_lyn/admin/api/login", ADMIN, {"email": "ops@x.io", "password": "a long enough password"})
        self.assertEqual(res.status, 200)
        self.assertEqual(call(app, "GET", "/_lyn/admin/api/schema", {**ADMIN, "cookie": cookies(res)}).status, 200)
        with patch.object(Permissions, "has_tables", return_value=True):  # (it went away a moment later)
            out = data(call(app, "GET", "/_lyn/admin/api/schema", {**ADMIN, "cookie": cookies(res)}))
        self.assertEqual((out["rbacSummary"]["roles"], out["rbacSummary"]["groups"]), (0, 0))

    def test_an_action_that_raises(self) -> None:
        """The developer reads why; somebody a password let in from elsewhere doesn't."""
        app = self.app(files={"ui/tools.lynpy": f'from lyn import admin\n\n\n@admin(title="Break")\ndef break_it():\n    raise ValueError("{SAID}")\n'})
        ask = {"id": "admin_rpc:break_it", "args": {}}
        out = data(call(app, "POST", "/_lyn/admin/api/invoke", ADMIN, ask))
        self.assertEqual((out["status"], out["error"], out["file"], out["line"]), (500, "can't connect to postgres://••••••••@db.internal/shop", "ui/tools.lynpy", 6))
        self.assertGreaterEqual(out["durationMs"], 0)
        app.admin(guard=lambda request: True)
        out = data(call(app, "POST", "/_lyn/admin/api/invoke", {**ADMIN, "x-forwarded-for": "192.0.2.7"}, ask))
        self.assertEqual((out["status"], out["error"], "file" in out), (500, "Internal Server Error", False))


if __name__ == "__main__":
    unittest.main()
