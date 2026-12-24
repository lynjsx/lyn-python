"""What Studio and the Admin Console answer has the names and types the shared pages expect: tests/studio_api_shapes.txt,
the `shapes` blocks of lyn-php's docs/studio-api.md, copied as they are."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import unittest
from datetime import datetime
from typing import Any
from unittest.mock import patch

from devtools_base import DevtoolsCase, Studio, call, cookies, data
from test_devtools_ui import FILE, SHA, GitHub
from lyn import App, Cache, Db, LiveHub, Mail, Queue, Schedule, activity_store
from lyn.activity_store import ActivityStore
from lyn.admin import Admin
from lyn.ui.registry import RemoteRegistry

HERE = os.path.dirname(os.path.abspath(__file__))
TOKEN = re.compile(r'"[^"]*"|<\w+>|\w+\??|[{}\[\]|:,]|\S')
NOT_HERE = ("workflows", "traces")
NAMES = ("string", "number", "bool", "null", "any", "true")
# Fields only some ports have something to say in
OTHER_PORTS = {
    "overview.phpVersion", "schema.phpVersion", "schema.items[].params[].phpType", "routes.endpoints[].params[].byRef",
    "routes.endpoints[].params[].nullable", "routes.endpoints[].params[].variadic", "diagnostics.problems[].severity",
    *(f"mail/message.attachments[].{f}" for f in ("name", "type", "bytes")),  # (its mails have none)
}  # fmt: skip
# and what this one says besides: the page shows neither
OURS = {"ui/export.bundle.language", "queue.jobs[].jobId", "queue.failed[].jobId", "overview.env[].fromFile", "overview.pythonVersion", "schema.pythonVersion", "schema.items[].params[].pyType", "routes.pages[].file", "routes.pages[].line",
        "routes.endpoints[].file", "routes.endpoints[].line"}  # fmt: skip


class Notation:
    """`{name: string, tags?: [string]}` as data: a shape is a list of what a value may be."""

    def __init__(self, text: str) -> None:
        self.tokens = TOKEN.findall(text)
        self.at = 0
        self.shape = self.either()
        if self.at < len(self.tokens):
            raise ValueError(f"Left over: {self.tokens[self.at:self.at + 8]}")

    def next(self, wanted: str | None = None) -> str:
        token = self.tokens[self.at] if self.at < len(self.tokens) else "the end"
        if wanted is not None and token != wanted:
            raise ValueError(f"Expected {wanted} before {self.tokens[self.at:self.at + 8]}")
        self.at += 1
        return token

    def peek(self) -> str:
        return self.tokens[self.at] if self.at < len(self.tokens) else ""

    def either(self) -> list[Any]:
        out: list[Any] = []
        while True:
            token = self.next()
            if token == "[":
                out.append(("list", self.either()))
                self.next("]")
            elif token == "{":
                fields: dict[str, Any] = {}
                while self.peek() not in ("}", ""):
                    name = self.next()
                    if not re.fullmatch(r"<\w+>|\w+\??", name) or name in fields:
                        raise ValueError(f"Not a field's name, or one that is there twice: {name}")
                    self.next(":")
                    fields[name] = self.either()
                    if self.peek() != "}":
                        self.next(",")
                self.next("}")
                out.append(("object", fields))
            elif token.startswith('"') or token in NAMES:
                out.append(token)
            else:
                raise ValueError(f"Not a type: {token}")
            if self.peek() != "|":
                return out
            self.next()


def shapes() -> dict[str, list[Any]]:
    with open(os.path.join(HERE, "studio_api_shapes.txt"), encoding="utf-8") as fh:
        text = re.sub(r"(?m)^#.*\n", "", fh.read())
    entries = [e for e in re.split(r"(?m)^(?=[a-z][\w/-]* = )", text) if e.strip()]
    return {name: Notation(shape).shape for name, shape in (e.split(" = ", 1) for e in entries)}


def problem(either: list[Any], value: Any, path: str, seen: set[str]) -> str | None:
    """What is wrong with `value`, the most telling of the shapes it could have; None when it fits."""
    said: list[str] = []
    for shape in either:
        here: set[str] = set()
        wrong = _problem_with(shape, value, path, here)
        if wrong is None:
            seen |= here
            return None
        said.append(wrong)
    return max(said, key=lambda s: len(s.split(" ")[0]))


def _problem_with(shape: Any, value: Any, path: str, seen: set[str]) -> str | None:
    is_ = f"{path} is {json.dumps(value)[:80]}"
    if isinstance(shape, str):
        number = isinstance(value, (int, float)) and not isinstance(value, bool)
        fits = {"string": isinstance(value, str), "number": number, "bool": isinstance(value, bool), "null": value is None,
                "true": value is True, "any": True}.get(shape, value == shape.strip('"'))  # fmt: skip
        return None if fits else f"{is_}, not {shape}"
    kind, inner = shape
    if kind == "list":
        if not isinstance(value, list):
            return f"{is_}, not a list"
        return next((p for i, item in enumerate(value) if (p := problem(inner, item, f"{path}[{i}]", seen))), None)
    if not isinstance(value, dict):
        return f"{is_}, not an object"
    other = next((types for name, types in inner.items() if name.startswith("<")), None)
    for name, types in inner.items():
        plain = name.rstrip("?")
        if name.startswith("<"):
            continue
        if plain not in value:
            if plain == name:
                return f"{path}.{plain} is documented but isn't there"
            continue
        seen.add(re.sub(r"\[\d+\]", "[]", f"{path}.{plain}"))
        if wrong := problem(types, value[plain], f"{path}.{plain}", seen):
            return wrong
    for name, item in value.items():
        if name in inner or f"{name}?" in inner:
            continue
        if other is None:
            if re.sub(r"\[\d+\]", "[]", f"{path}.{name}") in OURS:
                continue
            return f"{path}.{name} isn't in the document"
        if wrong := problem(other, item, f"{path}.{name}", seen):
            return wrong
    return None


def fields(either: list[Any], path: str) -> set[str]:
    out: set[str] = set()
    for shape in either:
        if isinstance(shape, tuple) and shape[0] == "list":
            out |= fields(shape[1], path + "[]")
        elif isinstance(shape, tuple):
            for name, types in shape[1].items():
                if not name.startswith("<"):
                    out |= {f"{path}.{name.rstrip('?')}"} | fields(types, f"{path}.{name.rstrip('?')}")
    return out


APP = {
    "ui/pages/index.lynpy": '''from lyn import Db


@rate_limit(max=5, per=60)
@auth("admin")
def rename(id: int, title: str = "x"):
    return {"id": id}


def broken_later():
    return 1 / 0


def Index():
    people = Db.table("users").count()  # (a query for the profiler: a page sends none of its own)
    theme = context("theme", "light")
    n = state(0)

    def go(e):
        rename(1, "y")

    return <main><Badge label="a" /><button onClick={go}>{n}{theme}</button><i>{people}</i></main>
''',
    "ui/pages/layout.lynpy": "def Layout(children=None):\n    return <div>{children}</div>\n",
    "ui/components/Badge.lynpy": "def Badge(label: str, tone: str = 'red'):\n    return <b>{label}{tone}</b>\n",
    "ui/api/cards.lynpy": '''@route("/api/cards/{id}", methods=["POST"])
@permission("cards.move")
@admin("Cards", type="form", title="Move a card", confirm="Sure?", fields={"to": {"options": ["a", "b"], "min": 1, "max": 9, "step": 1}})
def move(id: int, to: str, file: UploadedFile = None):
    """Moves it."""
    return {"ok": True}


@route("/api/cards")
@admin("Cards", type="table", columns=["title"])
def cards(page: int = 1):
    return {"items": []}


@admin("Cards", type="action")
def tidy(days: int = 3):
    return days
''',
    "lyn.json": json.dumps({"name": "Shapes", "middleware": ["stamp"], "bootstrap": "app/bootstrap.py", "migrations": "database/migrations"}),
    "app/bootstrap.py": '''import os
from lyn import Env, Middleware, Service

Env.load(os.path.join(os.path.dirname(os.path.dirname(__file__)), ".env"))
Middleware.define("stamp", lambda request, call_next: call_next(request))
Service.register("billing", ["http://127.0.0.1:9101"], secret="billing-secret-32-bytes-long-enough!")
''',
    ".env": "APP_NAME=Shapes\nAPP_KEY=0123456789abcdef0123456789abcdef\n",
    "database/migrations/2026_01_01_000000_create_notes.py": '''def up(schema, db):
    db.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY)")


def down(schema, db):
    db.execute("DROP TABLE notes")
''',
}


class NotationTest(unittest.TestCase):
    def test_it_is_read_strictly(self) -> None:
        for wrong in ("{a: string", "{a string}", "{a: text}", "[string", "{a: string} b", "{a: string, a: bool}", "{1-2: string}", "", "{a: string b: bool}"):
            with self.subTest(wrong), self.assertRaises(ValueError):
                Notation(wrong)

    def test_a_wrong_answer_is_noticed(self) -> None:
        shape = Notation('{id: number|string, kind: "a"|"b", tags?: [{n: number}], map: {<name>: bool}, ok: true}').shape
        good = {"id": 1, "kind": "a", "map": {"any": True}, "ok": True}
        self.assertIsNone(problem(shape, good, "x", set()))
        for change, said in (
            ({"kind": "c"}, 'x.kind is "c"'), ({"id": None}, "x.id is null"), ({"id": True}, "x.id is true"), ({"ok": False}, "x.ok is false, not true"),
            ({"map": {"a": 1}}, "x.map.a is 1, not bool"), ({"more": 1}, "x.more isn't in the document"), ({"tags": [{"n": "5"}]}, 'x.tags[0].n is "5", not number'),
            ({"tags": {"n": 5}}, "not a list"), ({"map": []}, "not an object"),
        ):  # fmt: skip
            with self.subTest(change):
                self.assertIn(said, problem(shape, {**good, **change}, "x", set()) or "")
        self.assertIn("x.ok is documented but isn't there", problem(shape, {k: v for k, v in good.items() if k != "ok"}, "x", set()) or "")


class ShapesTest(DevtoolsCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.shapes = shapes()

    def setUp(self) -> None:
        super().setUp()
        self.seen: set[str] = set()

    def fits(self, action: str, answer: Any) -> Any:
        self.assertIsNone(problem(self.shapes[action], answer, action, self.seen))
        return answer

    def all_seen(self, actions: list[str]) -> None:
        """A field nothing ever sends would be as wrong as one that is missing."""
        documented = set().union(*(fields(self.shapes[a], a) for a in actions))
        self.assertEqual(documented - self.seen - OTHER_PORTS, set())

    def full_app(self) -> App:
        app = self.app(files=APP)
        Db.connect(os.path.join(self.root, "app.sqlite"))
        self.users(("Root", "admin"), ("Mia", "member"), connect=False)
        return app

    def test_studio(self) -> None:
        kit = GitHub(registry={"components": [{"name": "Card", "file": FILE, "demo": FILE.replace("component/Card", "demo/Demo"), "docs": "components/Data/Card/README.md",
                                               "faq": "components/Data/Card/FAQ.md", "image": "components/Data/Card/card.svg", "website": "https://acme.example",
                                               "contributedAt": "2026-01-01", "tags": ["data"], "category": "Data", "author": "Acme"}]})  # fmt: skip
        self.addCleanup(RemoteRegistry.reset)
        RemoteRegistry.set_fetcher(kit)
        app = self.full_app()
        with patch.object(activity_store, "in_tests", lambda: False):
            ActivityStore.keep_in(app.project.config.cache_path)
        st = Studio(app)

        def ask(action: str, body: Any = None) -> Any:
            res = st.ask("GET" if body is None else "POST", action, body)
            self.assertEqual(res.status, 200, f"{action}: {res.body_string[:300]}")
            return self.fits(action.split("?")[0], data(res))

        for action in ("overview", "routes", "graph", "services", "middlewares", "impersonation", "migrations", "queue", "profiler", "ui/catalog", "diagnostics"):
            ask(action)
        ask("impersonation/start", {"id": 2})
        ask("impersonation")
        ask("impersonation/stop", {})
        ask("env/reveal", {"key": "APP_NAME"})
        ask("db/query", {"sql": "SELECT * FROM users"})
        ask("db/query", {"sql": "UPDATE users SET role = 'viewer' WHERE id = 2", "allowWrite": True})
        Db.connection().execute('CREATE TABLE "order-items" (id INTEGER PRIMARY KEY, "naïve ""x""" TEXT DEFAULT \'a\')')
        ask("db/tables")
        ask("db/rows?table=order-items")
        ask("migrations/run", {})
        ask("migrations")
        ask("migrations/rollback", {})

        def fail(payload: Any, job: Any) -> None:
            job.progress(40, "half")
            raise KeyError("no such address")

        Queue.use_database()
        Queue.define("mail", fail, max_attempts=1)
        Queue.define("fine", lambda payload, job: {"sent": 1})
        for _ in range(3):
            Queue.dispatch("mail", {"to": "a@x.io"})
        Queue.dispatch("fine", {}, delay=3600, unique_key="one")
        ask("queue")
        ask("queue/work", {})
        failed = ask("queue")["failed"]
        ask("queue/retry", {"id": failed[0]["id"]})
        ask("queue/retry", {"all": True})
        ask("queue/work", {"maxJobs": 1})
        Queue.dispatch("fine", {})
        ask("queue/work", {})
        ask("queue")
        ask("queue/forget", {"id": failed[1]["id"]})
        ask("queue/forget", {"all": True})
        ask("cache")
        Cache.put("cards.kept", 1, ttl=60)
        Cache.put("cards.always", 1)
        ask("cache")
        ask("cache/forget", {"key": "cards.kept"})
        ask("cache/flush", {})
        ask("ui/remote?repo=acme/kit")
        self.assertIsNone(ask("ui/remote?repo=acme/kit&branch=nope")["commit"])
        ask(f"ui/remote/preview?repo=acme/kit&file={FILE}")
        ask("ui/remote/install", {"repo": "acme/kit", "file": FILE, "commit": SHA})
        ask("ui/add", {"name": "Pagination"})
        ask("ui/crud", {"model": "Book", "fields": "title:string"})
        ask("ui/export", {"file": "ui/components/Badge.lynpy"})
        self.write("ui/components/Uses.lynpy", "def Uses():\n    return <Badge label='x' />\n")
        self.assertEqual(ask("ui/export", {"file": "ui/components/Uses.lynpy"})["bundle"]["requires"], ["Badge"])
        ask("ui/install", {"bundle": json.dumps({"schema": "lyn-ui/v1", "name": "Added", "source": "def Added():\n    return <b>1</b>\n"})})
        ask("profiler/clear", {})
        call(app, "GET", "/", {"authorization": "Bearer x"})
        call(app, "GET", "/nothing-here")
        call(app, "POST", "/api/cards/5?token=x", {"x-lyn-rpc": "1"}, {"to": "b"})
        call(app, "POST", "/_lyn/rpc", {"x-lyn-rpc": "1", "origin": "http://localhost:8080"}, {"fn": "rename", "args": [1]})
        ask("profiler")
        LiveHub.channel("orders")
        ask("live/send", {"channel": "orders", "payload": "1"})
        ask("live")
        Schedule.cron("tidy", "0 3 * * *", lambda: None)
        ask("schedules/run", {"id": "0:tidy"})  # (its own process doesn't know it)
        Schedule.run_task(Schedule.tasks()[0], datetime.now())
        self.assertTrue(ask("schedules")["tasks"][0]["lastRun"])
        Mail.deliver(to="a@x.io", subject="Hi", text="x", headers={"X-Kind": "hello"})
        ask("mail/message?id=" + ask("mail")["messages"][0]["id"])
        ask("mail/clear", {})
        ask("db/connections")
        self.write("ui/pages/bad.lynpy", "def Bad():\n    return <p></b>\n")
        ask("diagnostics")
        ask("graph")
        self.seen.add("db/tables.tables[].error")  # test_a_table_that_cannot_be_read
        self.all_seen([a for a in self.shapes if not a.startswith(("schema", "rbac", *NOT_HERE))])

    def test_the_admin_console(self) -> None:
        app = self.full_app()
        Admin.register("rebuild", lambda depth=1: {"ok": depth}, group="Jobs", type="action")
        app.admin()
        res = call(app, "POST", "/_lyn/admin/api/dev-login", {"x-lyn-admin": "1"}, {"id": 1})
        cookie = cookies(res)

        def ask(action: str, body: Any = None, method: str = "POST") -> Any:
            res = call(app, method if body is not None else "GET", f"/_lyn/admin/api/{action}", {"x-lyn-admin": "1", "cookie": cookie}, body)
            self.assertEqual(res.status, 200, f"{action}: {res.body_string[:300]}")
            return self.fits(action.split("?")[0], data(res))

        schema = ask("schema")
        kinds = {i["id"].split(":")[0]: (i["kind"], i["discovery"], i["icon"], i["description"]) for i in schema["items"]}
        self.assertEqual(kinds["registered"], ("admin_rpc", "registered", "", ""))
        taken: dict[str, set[str]] = {}
        for item in schema["items"]:
            for param in item["params"]:
                taken.setdefault(item["id"].split(":")[0], set()).add(param["source"])
        self.assertEqual((taken["endpoint"], taken["admin_rpc"], taken["registered"]), ({"query", "path", "body", "file"}, {"arg"}, {"arg"}))
        for group in schema["groups"]:
            self.assertEqual(sum(group["types"].values()), group["count"])

        ask("rbac/permissions", {"key": "cards.burn", "label": "Burn cards"})
        role = ask("rbac/roles", {"name": "Night shift", "permissions": ["cards.*", "cards.burn"]})["role"]
        group = ask("rbac/groups", {"name": "Night", "roleIds": [role["id"]], "memberIds": [2]})["group"]
        self.assertTrue(ask("rbac")["groups"][0]["roles"])
        ask("rbac/inspect?userId=2&check=cards.burn")
        ask("rbac/inspect?userId=1")
        ask("rbac/groups", {"id": group["id"]}, "DELETE")
        ask("rbac/roles", {"id": role["id"]}, "DELETE")
        ask("rbac/permissions", {"key": "cards.burn"}, "DELETE")
        self.all_seen(["schema", "rbac", "rbac/permissions", "rbac/roles", "rbac/groups", "rbac/inspect"])

    def test_with_nothing_there(self) -> None:
        self.write("lyn.json", "{}")
        app = App.from_config(self.root, hot=True)
        os.makedirs(os.path.join(self.root, "ui"), exist_ok=True)
        st = Studio(app)
        actions = ("overview", "routes", "graph", "services", "middlewares", "impersonation", "db/tables", "migrations", "queue", "cache", "profiler", "ui/catalog", "diagnostics", "live", "schedules", "mail", "db/connections")
        for action in actions:
            with self.subTest(action):
                self.fits(action, st.get(action))
        for action in ("schema", "rbac"):
            with self.subTest(action):
                self.fits(action, data(call(app, "GET", f"/_lyn/admin/api/{action}", {"x-lyn-admin": "1"})))
        Db.connect(":memory:")  # a database with nothing in it
        for action in ("overview", "db/tables", "db/connections", "migrations", "queue", "impersonation"):
            with self.subTest(action, database=True):
                self.fits(action, st.get(action))

    def test_a_table_that_cannot_be_read(self) -> None:
        path = os.path.join(self.root, "broken.sqlite")
        raw = sqlite3.connect(path)
        raw.execute("CREATE TABLE broken (id INTEGER PRIMARY KEY)")
        raw.execute("CREATE TABLE fine (id INTEGER PRIMARY KEY)")
        raw.execute("PRAGMA writable_schema = ON")
        raw.execute("UPDATE sqlite_master SET sql = 'CREATE VIRTUAL TABLE broken USING nosuchmodule(id)', rootpage = 0 WHERE name = 'broken'")
        raw.commit()
        raw.close()
        st = Studio(self.app())
        Db.connect(path)
        tables = self.fits("db/tables", st.get("db/tables"))["tables"]
        self.assertEqual([(t["name"], t["rows"], bool(t.get("error"))) for t in tables], [("broken", None, True), ("fine", 0, False)])


if __name__ == "__main__":
    unittest.main()
