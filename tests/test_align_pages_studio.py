"""Typed query parameters of pages, and Studio's Database tab."""

from __future__ import annotations

import os
import tempfile
import unittest

from lyn import App, AppTester, Config, Db, Project
from lyn.errors import CompileError

ORDERS = '''
def Orders(state: Query[str] = "open", page: Query[int] = 1, all: Query[bool] = False, tag: Query[list[str]] = [], hidden: bool = False):
    return <p>{state}|{page + 1}|{str(all)}|{",".join(tag)}|{str(hidden)}</p>
'''
MIGRATION = '''
def up(schema, db):
    schema.create("users", lambda t: (t.id(), t.string("name"), t.string("password_hash"), t.text("bio").nullable()))


def down(schema, db):
    schema.drop("users")
'''


class _Case(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.root = tmp.name
        self.addCleanup(tmp.cleanup)
        self.addCleanup(Db.reset)

    def client(self, files: dict[str, str], *, hot: bool = False) -> AppTester:
        for name, text in files.items():
            path = os.path.join(self.root, name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(text)
        cfg = Config(root=self.root)
        cfg.hot_reload = hot
        return AppTester(App(Project(cfg)))


class QueryParametersTest(_Case):
    def test_only_parameters_marked_so_are_set(self) -> None:
        http = self.client({"ui/pages/orders.lynpy": ORDERS})
        for url, shown in (
            ("/orders", "open|2|False||False"),
            ("/orders?state=paid&page=2&all=1&tag=a&tag=b", "paid|3|True|a,b|False"),
            ("/orders?page=x&hidden=1&nope=1", "open|2|False||False"),
            ("/orders?state=<b>", "&lt;b&gt;|2|False||False"),
        ):
            with self.subTest(url):
                http.get(url).assert_ok().assert_see(f"<p>{shown}</p>")

    def test_one_without_a_default_is_a_compile_error(self) -> None:
        with self.assertRaisesRegex(CompileError, r"page: Query\[...\] needs a default"):
            self.client({"ui/pages/orders.lynpy": "def Orders(page: Query[int]):\n    return <p>{page}</p>\n"})


class StudioDatabaseTest(_Case):
    STUDIO = {"X-Lyn-Studio": "1", "Host": "localhost"}

    def test_tables_rows_and_migrations(self) -> None:
        Db.connect(":memory:")
        http = self.client(
            {"ui/pages/index.lynpy": "def Index():\n    return <p>1</p>\n", "database/migrations/001_users.py": MIGRATION}, hot=True
        )
        data = http.get("/_lyn/studio/api/migrations", headers=self.STUDIO).assert_ok().json
        self.assertEqual([(m["migration"], m["status"]) for m in data["migrations"]], [("001_users", "pending")])
        ran = http.post_json("/_lyn/studio/api/migrations/run", {}, headers=self.STUDIO).assert_ok()
        ran.assert_json_path("applied", ["001_users"])
        self.assertEqual(ran.json["migrations"][0]["status"], "ran")
        for n in range(60):
            Db.table("users").insert({"name": f"U{n}", "password_hash": "pbkdf2$abc", "bio": "x" * 2000})
        data = http.get("/_lyn/studio/api/db/tables", headers=self.STUDIO).assert_ok().json
        users = next(t for t in data["tables"] if t["name"] == "users")
        self.assertEqual((users["rows"], [c["name"] for c in users["columns"]]), (60, ["id", "name", "password_hash", "bio"]))
        url = "/_lyn/studio/api/db/rows?table="
        page = http.get(url + "users&page=2&perPage=50", headers=self.STUDIO).assert_dont_see("pbkdf2").json
        first = page["items"][0]
        self.assertEqual((page["page"], page["lastPage"], len(page["items"])), (2, 2, 10))
        self.assertEqual((first["id"], first["name"], first["password_hash"]), (10, "U9", "••••••••"))
        self.assertEqual(len(first["bio"]), 1025)  # long values are cut
        http.get(url + "users%22%3B--", headers=self.STUDIO).assert_status(404)
        http.get(url + "users").assert_status(403)
        undone = http.post_json("/_lyn/studio/api/migrations/rollback", {}, headers=self.STUDIO).assert_ok()
        undone.assert_json_path("rolledBack", ["001_users"])

    def test_a_connection_that_fails_is_shown(self) -> None:
        def broken() -> Db.Connection:
            raise OSError("no such host")

        Db.register(broken)
        http = self.client({"ui/pages/index.lynpy": "def Index():\n    return <p>1</p>\n"}, hot=True)
        data = http.get("/_lyn/studio/api/db/tables", headers=self.STUDIO).assert_ok().json
        self.assertEqual((data["connected"], data["error"]), (False, "no such host"))
        http.post_json("/_lyn/studio/api/migrations/run", {}, headers=self.STUDIO).assert_status(500)


if __name__ == "__main__":
    unittest.main()
