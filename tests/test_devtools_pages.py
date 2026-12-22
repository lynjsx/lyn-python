"""Studio's and the Admin Console's pages (lyn/devui), used as a person does: the cases are in tests/js/pages, which run the
pages with what this port really answers about an app that has something in every section. All of them run in the small DOM of
dom.js; those of activity.js once more in jsdom (`npm ci --ignore-scripts`), which reads and writes HTML as browsers do."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import unittest
from typing import Any
from unittest.mock import patch
from urllib.parse import quote

from devtools_base import DevtoolsCase, Studio, call, cookies, data
from lyn import Cache, Db, LiveHub, Mail, Queue, Schedule, Service, activity_store
from lyn.activity_store import ActivityStore
from lyn.admin import Admin
from lyn.permissions import Permissions
from lyn.ui.registry import RemoteRegistry

HERE = os.path.dirname(os.path.abspath(__file__))
PAGES = os.path.join(HERE, "js", "pages")
NODE = shutil.which("node")
JSDOM = os.path.join(os.path.dirname(HERE), "node_modules", "jsdom")
COMMIT = "a1b2c3d4" * 5
LIBRARY = "components/Feedback/StatusBadge/"

FILES = {
    "lyn.json": '{"name": "Shop", "bootstrap": "app/bootstrap.py"}',
    ".env": "APP_NAME=Shop\nAPP_KEY=0123456789abcdef0123456789abcdef\n",
    "app/bootstrap.py": (
        "import os\n\nfrom lyn import Env, Middleware\n\nEnv.load(os.path.join(os.path.dirname(os.path.dirname(__file__)), '.env'))\n"
        "Middleware.define('stamp', lambda request, call_next: call_next(request))\n"
    ),
    "ui/pages/layout.lynpy": "def Layout(children=None):\n    cart = context('cart', [])\n    return <main><span>{len(cart)}</span>{children}</main>\n",
    "ui/pages/index.lynpy": (
        "@auth('admin')\n@admin('Cards', type='action', title='Save a card', confirm='Sure?', danger=True)\n"
        "def save_card(title: str, copies: int = 1) -> str:\n    return title * copies\n\n\n"
        "def Index():\n    cart = context('cart', [])\n    left = state(1)\n\n    def add(e):\n        saved = save_card('x')\n        left = left - 1\n\n"
        "    return <section><Card title=\"Cart\" count={len(cart)}><button onClick={add}>Add {left}</button></Card></section>\n"
    ),
    "ui/components/Card.lynpy": (
        "def Card(title: str, count: int = 0, children=None):\n    return <div permission=\"cards.view\"><h2>{title}</h2>{children}</div>\n"
    ),
    "ui/api/cards.lynpy": (
        "from lyn import Admin, UploadedFile, admin, auth, route\n\n\n"
        "@route('/api/cards')\n@auth\n@admin('Cards', type=Admin.TABLE, title='All cards', columns=['title', 'n'], fields={'status': {'label': 'Status', 'input': 'select',\n"
        "       'options': {'open': 'Open', 'done': 'Done'}, 'help': 'Which ones', 'placeholder': 'any'}})\n"
        "def cards(status: str = 'open', page: int = 1):\n    return {'items': [{'id': 1, 'title': 'One', 'n': 5}, {'id': 2, 'title': 'Two', 'n': 7}]}\n\n\n"
        "@route('/api/cards/import', method='POST')\n@admin('Cards', type=Admin.IMPORT, title='Import cards', columns=['title', 'n'])\n"
        "def import_cards(file: UploadedFile, dry_run: bool = False):\n    return {'imported': 0}\n\n\n"
        "@admin('Reports', type=Admin.STATS, title='Numbers', icon='chart', group_order=3)\n"
        "def card_numbers():\n    return {'cards': 2, 'open': True}\n"
    ),
    "database/migrations/2026_01_01_000001_create_notes.sql": "CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT);\n-- down\nDROP TABLE notes;\n",
}


def github(url: str) -> dict[str, Any]:
    """A library with one component, its demo, docs and picture."""
    if url.startswith("https://api.github.com/repos/"):
        return {"status": 200, "body": json.dumps({"sha": COMMIT})}
    item = {
        "name": "StatusBadge", "version": "1.1.0", "category": "Feedback", "author": "Jane Dev", "website": "https://janedev.example", "contributedAt": "2026-12-10",
        "description": "A small pill", "tags": ["badge", "status"], "file": f"{LIBRARY}component/StatusBadge.lynpy", "demo": f"{LIBRARY}demo/Demo.lynpy",
        "docs": f"{LIBRARY}docs/README.md", "faq": f"{LIBRARY}faq/FAQ.md", "image": f"{LIBRARY}preview.png",
    }  # fmt: skip
    for end, body in {
        "/registry.json": json.dumps({"components": [item]}),
        "/component/StatusBadge.lynpy": "def StatusBadge(label: str):\n    return <span>{label}</span>\n",
        "/demo/Demo.lynpy": "def Demo():\n    return <StatusBadge label=\"Online\" />\n",
        "/docs/README.md": "# StatusBadge\n\nA **pill**.\n",
        "/faq/FAQ.md": "## Why?\n\nBecause.\n",
    }.items():
        if url.endswith(end):
            return {"status": 200, "body": body}
    return {"status": 404, "body": "Not Found"}


class PagesTest(DevtoolsCase):
    def answers(self) -> dict[str, Any]:
        """Every answer the pages read, by the address they ask (without the API's prefix)."""
        self.addCleanup(RemoteRegistry.reset)
        RemoteRegistry.set_fetcher(github)
        self.addCleanup(lambda: [os.environ.pop(k, None) for k in ("APP_NAME", "APP_KEY")])
        self.users(("Ada", "admin"), ("Bob", "editor"), ("Cy", "viewer"))
        Db.connection().execute("UPDATE users SET email = lower(name) || '@example.com'")
        Service.register("billing", ["http://127.0.0.1:9/rpc"], secret="a secret of more than thirty-two characters")
        Admin.group("Cards", "tasks", 1, "Every card")
        Admin.register("rebuild", lambda: {"ok": True}, group="Maintenance", title="Rebuild the index")
        Cache.put("cards.all", [1, 2], ttl=60)
        Cache.put("cards.kept", [1])
        app = self.app(files=FILES)
        app.use(lambda request, call_next: call_next(request))
        app.admin()
        st = Studio(app)

        def fails(payload: Any, job: Any) -> None:
            raise RuntimeError("No paper")

        Queue.define("fails", fails, max_attempts=1)
        Queue.define("counts", lambda payload, job: job.progress(50, "Half"))
        Queue.dispatch("fails", {"n": 1})
        Queue.dispatch("counts", {"n": 2})
        Queue.work_all()
        Queue.dispatch("waits", {"n": 3}, delay=3600)

        Permissions.save_custom_permission("cards.print", "Print cards", "Cards", "On paper")
        role = Permissions.create_role("Editors", description="Who edit", permissions=["cards.view", "cards.print"])
        Permissions.create_user_group("Desk", description="The desk", role_ids=[role["id"]], member_ids=["2"])

        LiveHub.reset()  # (the jobs told theirs)
        LiveHub.channel("orders")
        LiveHub.channel("orders:*")
        LiveHub.notify("orders", {"id": 1, "note": "</script>"})
        LiveHub.notify("job:17", "finished")
        with patch.object(activity_store, "in_tests", lambda: False):
            ActivityStore.keep_in(app.project.config.cache_path)
        st.get("overview")  # Studio is in use: from here on mails and runs are kept

        def no_space() -> None:
            raise RuntimeError("No space left")

        Schedule.cron("clean-up", "0 3 * * *", lambda: None, timezone="Asia/Tokyo")
        Schedule.cron("report", "0 0 31 2 *", no_space)
        Schedule.cron("odd", "* * * * *", lambda: None)
        from datetime import datetime

        for task in Schedule.tasks()[:2]:
            Schedule.run_task(task, datetime.now())
        Schedule.tasks()[2].expression = "not a cron"  # (cron() refuses it)
        Mail.deliver(to=["Ann <ann@example.com>", "bob@example.com"], subject="Your order", text="It is on its way", from_addr="Shop <shop@example.com>",
                     html='<h1>Hello</h1><p><a href="https://shop.example/reset?token=abc">Choose a new password</a></p>',
                     headers={"Cc": "cy@example.com", "Bcc": "di@example.com", "Reply-To": "Desk <desk@example.com>", "X-Order": "7"})  # fmt: skip

        class Custom:
            def deliver(self, message: Any) -> bool:
                raise RuntimeError("smtp://app:S3cr/et@1@mail.example.com doesn't answer")

        Mail.use(Custom())
        with self.assertRaises(RuntimeError):
            Mail.deliver(to="eve@example.com", subject="", text="Hi", from_addr="shop@example.com")

        call(app, "GET", "/?q=1")
        call(app, "POST", "/_lyn/rpc", {"x-lyn-rpc": "1", "origin": "http://localhost:8080"}, {"fn": "save_card", "args": ["x"]})
        call(app, "GET", "/api/cards")

        remote = f"repo={RemoteRegistry.DEFAULT_REPO}"
        actions = ["overview", "routes", "services", "middlewares", "impersonation", "db/connections", "db/tables", "db/rows?table=users&page=1", "migrations", "queue",
                   "live", "schedules", "mail", "cache", "ui/catalog", f"ui/remote?{remote}&branch=main"]  # fmt: skip
        answers = {a: self.read_action(st, a) for a in actions}
        for mail in answers["mail"]["messages"]:
            answers[f"mail/message?id={mail['id']}"] = self.read_action(st, f"mail/message?id={mail['id']}")
        broken = self.write("ui/components/Broken.lynpy", "def Broken():\n    return <div>\n")
        lost = self.write("ui/components/Lost.lynpy", 'def Lost():\n    return <Missing title="x" />\n')
        for action in ("graph", "diagnostics"):
            answers[action] = self.read_action(st, action)
        os.remove(broken)
        os.remove(lost)
        for file in ("component/StatusBadge.lynpy", "demo/Demo.lynpy", "docs/README.md", "faq/FAQ.md"):
            action = f"ui/remote/preview?file={LIBRARY}{file}&{remote}&branch={COMMIT}"
            answers[action] = self.read_action(st, action)
        answers["profiler"] = self.read_action(st, "profiler")

        res = call(app, "POST", "/_lyn/admin/api/dev-login", {"x-lyn-admin": "1"}, {"id": 1})
        console = {"dev-login": data(res)}
        self.assertTrue(console["dev-login"]["ok"])
        for action in ("schema", "docs", "rbac", "rbac/inspect?userId=2&check=cards.view"):
            res_ = call(app, "GET", f"/_lyn/admin/api/{action}", {"x-lyn-admin": "1", "cookie": cookies(res)})
            self.assertEqual(res_.status, 200, res_.body_string)
            console[action] = data(res_)
        return {"studio": answers, "admin": console}

    def read_action(self, st: Studio, action: str) -> Any:
        res = st.ask("GET", quote(action, safe="/?&="))
        self.assertEqual(res.status, 200, f"{action}: {res.body_string[:300]}")
        return data(res)

    def cases(self, *files: str) -> set[str]:
        found = {name for f in files for name in re.findall(r"(?m)^ {2,4}async (\w+)\(\) \{$", self.read(os.path.join(PAGES, f)))}
        self.assertGreater(len(found), 10)
        return found

    def pages(self, answers: str, cases: set[str], *only: str, dom: str = "./dom.js") -> None:
        command = [str(NODE), os.path.join(PAGES, "pages.js"), os.path.join(os.path.dirname(HERE), "lyn", "devui"), answers, *only]
        done = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", timeout=600, env={**os.environ, "LYN_TEST_DOM": dom})
        seen = set()
        for line in done.stdout.splitlines():
            case = json.loads(line)
            seen.add(case["name"])
            with self.subTest(case["name"], dom=dom):
                self.assertTrue(case["ok"], case["message"][:2000])
        self.assertEqual((seen, done.stderr), (cases, ""))

    def answers_of_nothing(self, database: bool) -> dict[str, Any]:
        """What an app with nothing in it answers: no .env, jobs, mail or panels, and no database, or an empty one."""
        self.reset()
        self.root = self.folder()
        self.addCleanup(RemoteRegistry.reset)
        RemoteRegistry.set_fetcher(lambda url: {"status": 200, "body": '{"components": []}'} if url.endswith("/registry.json") else github(url))
        if database:
            Db.connect(":memory:")
        app = self.app({"name": "Empty"})
        os.remove(os.path.join(self.root, "ui/pages/index.lynpy"))
        st = Studio(app)
        remote = f"ui/remote?repo={RemoteRegistry.DEFAULT_REPO}&branch=main"
        actions = ["overview", "routes", "graph", "services", "middlewares", "impersonation", "db/connections", "db/tables", "migrations", "queue", "live", "schedules", "mail", "cache", "profiler", "ui/catalog", remote, "diagnostics"]
        answers = {"studio": {a: self.read_action(st, a) for a in actions}, "admin": {}}
        for action in ("schema", "docs", "rbac"):  # (after the profiler: it has the start of each answer, tokens and all)
            res = call(app, "GET", f"/_lyn/admin/api/{action}", {"x-lyn-admin": "1"})
            self.assertEqual(res.status, 200, res.body_string)
            answers["admin"][action] = data(res)
        self.assertEqual(answers["studio"]["routes"]["pages"], [])
        for path, status in (("studio/api/db/rows?table=users", 404 if database else 400), ("studio/api/mail/message?id=1", 404), ("admin/login", 200), ("admin", 200), ("studio", 200)):
            self.assertEqual(call(app, "GET", f"/_lyn/{path}", {"x-lyn-studio": "1"}).status, status, path)
        if database:
            self.assertEqual(Db.connection().tables(), [], "looking makes no tables")
        return answers

    @unittest.skipIf(NODE is None and "CI" not in os.environ, "needs Node")
    def test_every_view_opens(self) -> None:
        """No script error, no `undefined` or `null` where a person reads, for an app with something everywhere and for one
        with nothing. (smoke.js is lyn-php's, for every port.)"""
        for name, answers in (("full", self.answers()), ("empty", self.answers_of_nothing(True)), ("no database", self.answers_of_nothing(False))):
            with self.subTest(name):
                file = self.write("answers.json", json.dumps(answers))
                command = [str(NODE), os.path.join(PAGES, "smoke.js"), file, os.path.join(os.path.dirname(HERE), "lyn", "devui")]
                done = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", timeout=300)
                self.assertEqual((done.returncode, done.stderr), (0, ""), done.stdout[:4000])

    @unittest.skipIf(NODE is None and "CI" not in os.environ, "needs Node")
    def test_the_pages(self) -> None:
        answers = self.write("answers.json", json.dumps(self.answers()))
        activity = self.cases("activity.js")
        self.pages(answers, self.cases("pages.js", "access.js") | activity)
        if not os.path.isdir(JSDOM):
            self.assertNotIn("CI", os.environ, "CI has jsdom (npm ci --ignore-scripts)")
            self.skipTest("the Activity pages ran without jsdom: npm ci --ignore-scripts")
        self.pages(answers, activity, "activity", dom="./jsdom.js")


if __name__ == "__main__":
    unittest.main()
