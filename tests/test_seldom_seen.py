"""What happens seldom: files saved badly while the dev server runs, answers of other servers, mistakes in schedules."""

from __future__ import annotations

import contextlib
import http.server
import io
import json
import math
import os
import threading
import time
import unittest
from typing import Any
from unittest.mock import patch

from devtools_base import Studio, call
from test_devtools_studio import StudioCase

from lyn import App, Auth, Config, Db, Project, _http, _json, _sql_columns
from lyn.cli import Cli
from lyn.config import ConfigError
from lyn.graph import build_graph
from lyn.ui import UiKit


class SavedBadlyTest(StudioCase):
    def setUp(self) -> None:
        super().setUp()
        self.clock = time.time() + 5

    def edit(self, rel: str, text: str) -> None:
        self.write(rel, text)
        self.clock += 5
        os.utime(os.path.join(self.root, rel), (self.clock, self.clock))

    def test_lyn_json_while_the_server_runs(self) -> None:
        app = self.app({"name": "One"}, files={"ui/pages/index.lynpy": "def Index():\n    return <p>hi</p>\n"})
        self.assertEqual(call(app, "GET", "/").status, 200)
        self.edit("lyn.json", '{"name": ')
        for _ in range(2):  # on each request, until it is right
            res = call(app, "GET", "/")
            self.assertEqual((res.status, "lyn.json" in res.body_string), (500, True))
        self.edit("lyn.json", '{"name": "Two"}')
        self.assertEqual((call(app, "GET", "/").status, app.project.config.name), (200, "Two"))
        with patch.object(Config, "load_file", side_effect=OSError("being saved")):
            self.edit("lyn.json", '{"name": "Three"}')
            self.assertEqual(call(app, "GET", "/").status, 200)

    def test_an_app_that_did_not_read_its_settings_from_the_file(self) -> None:
        self.write("ui/pages/index.lynpy", "def Index():\n    return <p>hi</p>\n")
        self.write("lyn.json", "{")
        app = App(Project(Config(root=self.root))).hot()
        self.assertEqual(call(app, "GET", "/").status, 200)
        self.assertRaises(ConfigError, Config.load_file, self.root)

    def test_a_bootstrap_file_that_cannot_be_read_as_python(self) -> None:
        st = Studio(self.app({"bootstrap": "app/bootstrap.py"}, files={"app/bootstrap.py": "x = 1\n"}))
        self.edit("app/bootstrap.py", "x = 1\ndef (:\n")
        found = build_graph(st.app.project)["problems"]
        self.assertEqual([(p["file"], p["line"]) for p in found], [("app/bootstrap.py", 2)])


class ScheduleListTest(StudioCase):
    def test_mistakes_are_told(self) -> None:
        self.write("lyn.json", '{"bootstrap": "app/bootstrap.py"}')
        self.write("app/bootstrap.py", (
            "from lyn import Schedule\n\nSchedule.cron('bad', '99 * * * *', lambda: 1)\nSchedule.daily_at('noon', '25:00', lambda: 1)\n"
            "Schedule.cron('ok', '0 3 * * *', lambda: 1)\nSchedule.cron('never', '0 0 31 2 *', lambda: 1)\n"
        ))  # fmt: skip
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(Cli.run(["schedule:list", self.root]), 0)
        lines = {line.split()[0]: line for line in out.getvalue().splitlines()}
        self.assertRegex(lines["bad"], r"never runs: '99 \* \* \* \*' isn't a cron expression: '99' is out of range")
        self.assertIn("'25:00' isn't a time of the day", lines["noon"])
        self.assertRegex(lines["ok"], r"next \d{4}-\d\d-\d\d 03:00")
        self.assertTrue(lines["never"].endswith("next -"))


class OtherServer(http.server.BaseHTTPRequestHandler):
    seen: list[tuple[str, str, str | None, bytes]] = []

    def answer(self) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.seen.append((self.command, self.path, self.headers.get("Authorization"), body))
        status = {"/moved": 302, "/none": 404}.get(self.path, 200)
        self.send_response(status)
        if status == 302:
            self.send_header("Location", "/elsewhere")
        text = f"{status} é".encode()
        self.send_header("Content-Length", str(len(text)))
        self.end_headers()
        self.wfile.write(text)

    do_GET = do_POST = answer

    def log_message(self, *args: Any) -> None:
        pass


class HttpClientTest(unittest.TestCase):
    """What OAuth and the mail services are asked with."""

    def test_an_answer_of_any_status_and_no_redirect(self) -> None:
        OtherServer.seen = []
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), OtherServer)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        at = f"http://127.0.0.1:{server.server_address[1]}"
        self.assertEqual(_http.send("get", f"{at}/ok"), (200, "200 é"))
        self.assertEqual(_http.send("POST", f"{at}/none", {"authorization": "Bearer x"}, "née"), (404, "404 é"))
        # A redirect is told, not followed: the next host would get the Authorization header
        self.assertEqual(_http.send("GET", f"{at}/moved", {"authorization": "Bearer x"}), (302, "302 é"))
        self.assertEqual(OtherServer.seen, [("GET", "/ok", None, b""), ("POST", "/none", "Bearer x", "née".encode()), ("GET", "/moved", "Bearer x", b"")])
        for url in ("file:///etc/hosts", "ftp://x.example/", "//x.example"):
            with self.assertRaisesRegex(ValueError, "Not an http"):
                _http.send("GET", url)


class SmallPartsTest(StudioCase):
    def test_what_is_no_number_in_json(self) -> None:
        class Money:
            def __str__(self) -> str:
                return "5 EUR"

        self.assertEqual(json.loads(_json.dumps({"a": [math.nan, 1.5, (math.inf,)], "b": Money()})), {"a": [None, 1.5, [None]], "b": "5 EUR"})

    def test_a_dollar_quoted_text_is_a_text(self) -> None:
        found = _sql_columns.placeholders("UPDATE t SET note = $a$ secret = ? $a$, token = ?")
        self.assertEqual([p.columns for p in found], [["token"]])

    def test_the_profiler_names_an_error_the_app_answered_with(self) -> None:
        answers = {
            "json": "Response.json({'ok': False, 'error': 'the printer is on fire'}, status=503)", "text": "Response.text('gone', status=502)",
            "list": "Response.json([1], status=500)", "fine": "Response.text('no', status=404)",
        }  # fmt: skip
        code = "from lyn import Response\n" + "".join(f"\n\n@route('/{name}')\ndef {name}_():\n    return {answer}\n" for name, answer in answers.items())
        st = self.studio(files={"ui/api/e.lynpy": code})
        for name in answers:
            call(st.app, "GET", f"/{name}")
        told = {r["uri"]: r["error"] for r in st.get("profiler")["entries"]}
        self.assertEqual({k: told[f"/{k}"] for k in answers}, {"json": "the printer is on fire", "text": "HTTP 502", "list": "HTTP 500", "fine": None})

    def test_a_users_table_without_the_column_asked_for(self) -> None:
        Db.connect(":memory:")
        Db.connection().execute("CREATE TABLE users (name TEXT)")
        self.assertIsNone(Auth.account(1))
        self.assertIsNone(Auth.account_by_email("a@b.c"))

    def test_a_bundle_goes_into_an_app_with_a_broken_file(self) -> None:
        """What such an app has isn't known: nothing is refused for a component that seems to be missing."""
        self.write("ui/pages/index.lynpy", "def Index(:\n")
        self.assertIsNone(UiKit.names_in(self.root))
        bundle = {"schema": "lyn-ui/v1", "language": "python", "name": "Chip", "source": "def Chip():\n    return <i>x</i>\n", "requires": ["Frame"]}
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(Cli.run(["ui:install", self.write("c.lyn-ui.json", json.dumps(bundle)), self.root]), 0)
        self.assertTrue(os.path.isfile(os.path.join(self.root, "ui/components/Chip.lynpy")))


if __name__ == "__main__":
    unittest.main()
