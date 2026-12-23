"""Rules of Studio, lyn.json and accounts that no larger test would miss."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import unittest
from typing import Any
from unittest.mock import patch

from devtools_base import SECRET, Studio, call, cookies
from test_devtools_studio import StudioCase
from test_devtools_ui import CARD, DEMO, FILE, SHOWN, GitHub

from lyn import Auth, Config, Db, Live, Project
from lyn.cli import Cli
from lyn.errors import LynError
from lyn.runtime import live_transports
from lyn.ui import RemoteRegistry, UiKit


class ConnectionTest(StudioCase):
    def test_the_bootstrap_files_connection_wins(self) -> None:
        for name in ("theirs", "ours"):
            db = sqlite3.connect(os.path.join(self.root, f"{name}.sqlite"))
            db.execute("CREATE TABLE who (name TEXT)")
            db.execute("INSERT INTO who VALUES (?)", (name,))
            db.commit()
            db.close()
        self.write("app/bootstrap.py", f"from lyn import Db\n\nDb.connect({os.path.join(self.root, 'theirs.sqlite')!r})\n")
        for bootstrap, name in (("app/bootstrap.py", "theirs"), (None, "ours")):
            Db.reset()
            self.app({"sources": ["ui"], "database": "ours.sqlite", **({"bootstrap": bootstrap} if bootstrap else {})})
            self.assertEqual(Db.table("who").first(), {"name": name})

    def test_a_folder_for_components_outside_the_sources(self) -> None:
        """It is one of the sources then: a page finds what `ui:add` put there."""
        self.write("parts/Badge.lynpy", "def Badge():\n    return <b>from parts</b>\n")
        app = self.app({"sources": ["ui"], "components": "parts"}, files={"ui/pages/index.lynpy": "def Index():\n    return <Badge />\n"})
        self.assertEqual((app.project.config.problems, os.path.relpath(UiKit.components_dir(self.root), self.root)), ([], "parts"))
        self.assertIn("<b>from parts</b>", call(app, "GET", "/").body_string)

    @unittest.skipIf(os.name == "nt", "file modes")
    def test_the_mode_of_a_new_apps_env_file(self) -> None:
        for before, mode in ((None, 0o600), ("A=1\n", 0o644)):
            root = self.folder()
            if before is not None:
                os.chmod(self.write(".env", before, root), mode)
            with patch("sys.stdout"):
                self.assertEqual(Cli.run(["new", root]), 0)
            path = os.path.join(root, ".env")
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), mode)
            self.assertEqual(before is None, "APP_KEY=" in self.read(path))


class AccountTest(StudioCase):
    def test_an_id_is_the_rows_own(self) -> None:
        self.users(("Ann", "admin"), ("Bob", "member"))
        self.assertEqual([Auth.account(i)["name"] for i in (1, "1", 2)], ["Ann", "Ann", "Bob"])  # type: ignore[index]
        for wrong in ("007", "01", " 1", "1 ", "1.0", 1.0, True, None, "", [1], 2**80, "1 OR 1=1"):
            self.assertIsNone(Auth.account(wrong), wrong)
            with self.assertRaises(LynError):
                self.impersonate(wrong)

    def test_an_account_by_its_address(self) -> None:
        self.assertIsNone(Auth.account_by_email("ann@x.io"))  # (no database)
        db = Db.connect(":memory:")
        self.assertIsNone(Auth.account_by_email("ann@x.io"))
        db.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, email TEXT, password TEXT)")
        for email in ("ann@x.io", "Bob@x.io", ""):
            db.table("users").insert({"email": email, "password": "hash"})
        for asked, found in (("ann@x.io", 1), (" Ann@X.io ", 1), ("Bob@x.io", 2), ("bob@x.io", None), ("", None), ("  ", None)):
            self.assertEqual((Auth.account_by_email(asked) or {}).get("id"), found, asked)
        self.assertEqual(Auth.account_by_email("ann@x.io"), {"id": 1, "email": "ann@x.io"})

    def test_an_app_without_a_users_table(self) -> None:
        """Its accounts are somewhere else: the id is all there is. The mark goes over https only where the page came so, and in production."""
        from lyn.http.request import Request

        for secure, production in ((False, False), (True, False), (True, True)):
            with patch.dict(os.environ, {"LYN_ENV": "production" if production else "development"}), Auth.request_scope(lambda: Request.build(method="GET", path="/", scheme="https" if secure and not production else "http")):  # noqa: B023
                Auth.set_secret(SECRET)
                self.assertEqual((Auth.is_impersonating(), Auth.impersonator_id()), (False, None))
                Auth.impersonate(5)
                self.assertEqual(Auth.user(), {"id": 5})
                Auth.impersonate(6)
                self.assertEqual((Auth.user(), Auth.is_impersonating(), Auth.impersonator_id()), ({"id": 6}, True, None))
                mark = next(c for c in Auth.take_response_cookies() if c.startswith(Auth.IMPERSONATION_COOKIE))
                self.assertEqual("; Secure" in mark, secure, mark)
                Auth.stop_impersonating()
                self.assertEqual((Auth.user(), Auth.is_impersonating()), (None, False))

    def impersonate(self, who: Any) -> None:
        from lyn.http.request import Request

        with Auth.request_scope(lambda: Request.build(method="GET", path="/")):
            Auth.impersonate(who)

    def test_the_mark_of_a_taken_over_account_counts_for_that_account_only(self) -> None:
        self.users(("Ann", "admin"), ("Bob", "member"), ("Cid", "member"))
        me = "from lyn import Auth\n\n\n@route('/me')\ndef me():\n    return [(Auth.user() or {}).get('id'), Auth.is_impersonating(), Auth.impersonator_id()]\n\n\n"
        app = self.app(files={"ui/api/me.lynpy": me + "@route('/as')\ndef go(who: int):\n    Auth.login(Auth.account(who), remember=600)\n    return 1\n\n\n"
                              "@route('/back')\ndef back():\n    Auth.stop_impersonating()\n    return 1\n"})  # fmt: skip
        Auth.set_secret(SECRET)
        jar = cookies(call(app, "GET", "/as?who=1"))
        st = Studio(app)
        st.cookie = jar
        self.assertEqual(st.post("impersonation/start", {"id": 2})[0], 200)
        jar = st.cookie
        self.assertEqual(json.loads(call(app, "GET", "/me", {"cookie": jar}).body_string), [2, True, 1])
        # Somebody signs in with this browser as an account of their own: nobody is behind them, and "back" isn't Ann
        jar = cookies(call(app, "GET", "/as?who=3", {"cookie": jar}), jar)
        self.assertEqual(json.loads(call(app, "GET", "/me", {"cookie": jar}).body_string), [3, False, None])
        jar = cookies(call(app, "GET", "/back", {"cookie": jar}), jar)
        self.assertNotEqual(json.loads(call(app, "GET", "/me", {"cookie": jar}).body_string)[0], 1)


class ComponentsTest(StudioCase):
    def setUp(self) -> None:
        super().setUp()
        self.addCleanup(RemoteRegistry.reset)

    def test_a_path_is_no_bundle(self) -> None:
        """What Studio's page sends is the bundle's text: a path would let it read files of the computer."""
        bundle = json.dumps({"schema": "lyn-ui/v1", "language": "python", "name": "Chip", "source": "def Chip():\n    return <i>x</i>\n"})
        path = self.write("chip.lyn-ui.json", bundle)
        st = self.studio()
        for given in (path, "chip.lyn-ui.json", f"file://{path}", {"path": path}):
            self.assertIn(st.post("ui/install", {"bundle": given})[0], (400, 422), given)
        self.assertFalse(os.path.exists(os.path.join(self.root, "ui", "components")))
        self.assertEqual(st.post("ui/install", {"bundle": bundle})[0], 200)

    def test_a_demo_is_of_the_same_commit_as_its_component(self) -> None:
        """The branch may move between the two downloads."""
        hub, commits = GitHub(), "https://api.github.com/repos/acme/kit/commits/main"
        raw = "https://raw.githubusercontent.com/acme/kit/"
        for n in range(1, 9):
            sha = f"{n:040x}"
            hub.answers |= {f"{raw}{sha}/{FILE}": (200, CARD.replace("<article>", f"<article>v{n} ")), f"{raw}{sha}/{SHOWN}": (200, DEMO.replace("shown", f"demo{n}"))}
        moves = iter(range(1, 9))

        def fetch(url: str) -> dict[str, Any]:
            if url == commits:
                hub.answers[commits] = (200, json.dumps({"sha": f"{next(moves):040x}"}))
            return hub(url)

        RemoteRegistry.set_fetcher(fetch)
        with patch("lyn.ui.registry.COMMIT_TTL", 0), patch("lyn.ui.studio.render_remote_demo", lambda name, source, demo: source + demo):
            shown = call(self.studio().app, "GET", f"/_lyn/studio/api/ui/remote/demo?repo=acme/kit&file={FILE}&demo={SHOWN}", {"sec-fetch-site": "same-origin"}).body_string
        self.assertIn("v1", shown)
        self.assertIn("demo1", shown)


class LiveListTest(StudioCase):
    def test_the_channels_of_the_newest_thousand_events(self) -> None:
        Db.connect(":memory:")
        Live.use_database()
        st = self.studio()
        Live.notify("first", 1)
        with Db.transaction():
            for i in range(999):
                Live.notify("news", i)
        self.assertEqual([c["name"] for c in st.get("live")["channels"]], ["news", "first"])
        Live.notify("news", "one more")
        self.assertEqual([c["name"] for c in st.get("live")["channels"]], ["news"])

    def test_a_long_payload_is_cut_by_the_database(self) -> None:
        Db.connect(":memory:")
        Live.use_database()
        Live.notify("news", "é" * 2_000_000)
        rows: list[Any] = []
        query = type(Db.connection()).query

        def seen(self: Any, *args: Any, **kwargs: Any) -> Any:
            rows.extend(found := query(self, *args, **kwargs))
            return found

        st = self.studio()
        with patch.object(type(Db.connection()), "query", seen):
            self.assertLess(len(st.get("live")["events"][0]["payload"]), 8200)
        self.assertLessEqual(max(len(str(v)) for row in rows for v in row.values()), live_transports.LISTED_TEXT)
        self.assertTrue(Project(Config.load_file(self.root)))


if __name__ == "__main__":
    unittest.main()
