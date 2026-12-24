"""A request asks for nothing that its answer doesn't need: no query, no connection, no look at the disk."""

from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from lyn import App, AppTester, Auth, Db, Permissions
from lyn.db import Connection, record_queries, recorded_queries, stop_recording

PAGES = {
    "plain.lynpy": "def Plain():\n    return <p>Plain</p>\n",
    "counter.lynpy": (
        "def add_up(a: int, b: int):\n    return a + b\n\n\ndef Counter():\n    n = state(0)\n"
        "    return <button onClick={lambda: (n := add_up(n, 1))}>{n}</button>\n"
    ),
    "asks.lynpy": (
        "def Asks():\n    n = state(0)\n"
        '    return <button onClick={lambda: (n := n + 1)}>{"may" if n > 0 and is_allowed("tasks.edit") else "may not"}</button>\n'
    ),
    "on_server.lynpy": '@route("/on-server")\ndef OnServer():\n    return <p>{"may" if is_allowed("tasks.edit") else "may not"}</p>\n',
    "api.lynpy": '@route("/api/ping")\ndef ping():\n    return {"pong": True}\n\n\n@route("/note", method="POST")\ndef note():\n    return {"ok": 1}\n',
}


class RequestsWithoutWorkTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.addCleanup(Db.reset)
        self.addCleanup(Permissions.reset)
        self.addCleanup(Auth.configure, current_user_resolver=None)
        for folder in ("ui/pages", "public"):
            os.makedirs(os.path.join(self.dir, folder))
        self.write("lyn.json", "{}")
        for name, code in PAGES.items():
            self.write("ui/pages/" + name, code)
        Db.reset()
        Permissions.reset()
        self.user: dict | None = None
        Auth.configure(current_user_resolver=lambda: self.user)
        self.http = AppTester(App.from_config(self.dir))

    def write(self, name: str, text: str) -> None:
        with open(os.path.join(self.dir, name), "w", encoding="utf-8") as out:
            out.write(text)

    def ask(self, path: str) -> tuple[str, list[str], list[str]]:
        """The answer, the statements it ran and the paths it looked for"""
        looked: list[str] = []
        real = os.stat

        def stat(name, *args, **kwargs):
            looked.append(str(name))
            return real(name, *args, **kwargs)

        recording = record_queries()
        try:
            with patch("os.stat", stat):
                res = self.http.rpc("add_up", [1, 2]) if path == "add_up" else self.http.get(path)
            return res.assert_ok().body, [q["sql"] for q in recorded_queries()], looked
        finally:
            stop_recording(recording)

    def test_pages_endpoints_and_server_functions(self) -> None:
        Db.connect(os.path.join(self.dir, "app.sqlite"))
        with patch.object(Connection, "_ensure_sqlite", side_effect=AssertionError("the database was opened")):
            for path in ("/plain", "/counter", "/api/ping", "add_up"):
                self.ask(path)
        Permissions.create_role("Editor", permissions=["tasks.edit"])
        for user in (None, {"id": 7}):
            self.user = user
            for path in ("/plain", "/counter", "/api/ping", "add_up"):
                with self.subTest(path, user=user):
                    body, queries, looked = self.ask(path)
                    self.assertEqual((queries, looked), ([], []))
                    self.assertNotIn('<meta name="lyn-permissions"', body)

    def test_only_pages_that_ask_in_the_browser_have_the_list(self) -> None:
        Db.connect(os.path.join(self.dir, "app.sqlite"))
        self.assertNotIn('<meta name="lyn-permissions"', self.ask("/asks")[0])  # no roles, no list
        role = Permissions.create_role("Editor", permissions=["tasks.edit"])
        Permissions.create_user_group("Editors", role_ids=[role["id"]], member_ids=["7"])
        self.assertIn('<meta name="lyn-permissions" content="[]">', self.ask("/asks")[0])
        self.user = {"id": 7}
        self.assertIn("tasks.edit&quot;]", self.ask("/asks")[0])
        body = self.ask("/on-server")[0]
        self.assertIn("<p>may</p>", body)
        self.assertNotIn('<meta name="lyn-permissions"', body)

    def test_a_public_file_is_looked_for_once_for_each_page(self) -> None:
        self.write("public/s.css", "p{}")
        self.assertNotEqual(self.ask("/plain")[2], [])
        self.assertEqual(self.ask("/plain")[2], [])
        self.assertEqual(self.ask("/s.css")[0], "p{}")
        # A file at the address of an endpoint for another method is still served
        self.http.post("/note", {}).assert_ok()
        self.write("public/note", "a file")
        self.assertEqual(self.ask("/note")[0], "a file")
        # With hot reload every request looks: the files change while the app runs
        self.http = AppTester(App.from_config(self.dir, hot=True))
        self.ask("/counter")
        self.write("public/counter", "a new file")
        self.assertEqual(self.ask("/counter")[0], "a new file")


if __name__ == "__main__":
    unittest.main()
