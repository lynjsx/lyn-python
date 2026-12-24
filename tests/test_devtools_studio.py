"""Studio's API at its edges: odd names and values, ids of every kind, no database, no queue, the same action twice at
once, broken bodies, what the profiler keeps, and production."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from typing import Any
from unittest.mock import patch

from devtools_base import SECRET, DevtoolsCase, Studio, call, data, together
from lyn import App, Auth, Cache, Db, Queue
from lyn import sql_guard, table_reader
from lyn.cache import FileStore
from lyn.db import Connection
from lyn.env import Env
from lyn.errors import LynError
from lyn.http.request import Request
from lyn.http.response import Response
from lyn.migrations import Migrator
from lyn.service import Service
from lyn.ui.registry import RemoteRegistry

BIG = 2**53 + 1
ODD_NAMES = ('order-items', 'two words', 'he said "hi"', "it's", "`tick`", "[x]", "größe", "日本", "\U0001f600", "</script>", "a;b", "100%", "new\nline", "select", "?")


class StudioCase(DevtoolsCase):
    def studio(self, *args: Any, **kwargs: Any) -> Studio:
        return Studio(self.app(*args, **kwargs))


class BodiesTest(StudioCase):
    ACTIONS = ("env/reveal", "impersonation/start", "impersonation/stop", "db/query", "migrations/run", "migrations/rollback", "queue/work",
               "queue/retry", "queue/forget", "cache/forget", "cache/flush", "profiler/clear", "ui/add", "ui/crud", "ui/export", "ui/install",
               "ui/remote/install", "live/send", "schedules/run", "mail/clear")  # fmt: skip

    def test_no_body_is_an_answer_not_a_crash(self) -> None:
        st = self.studio()
        Db.connect(":memory:")
        wrong = {k: v for k, v in zip(("id", "sql", "key", "name", "model", "file", "bundle", "maxJobs", "email"), [[1], {"a": 1}, 5, True, 1.5, [], {}, "x", 7])}
        for action in self.ACTIONS:
            for body in (None, {}, [], "text", 5, True, b"null", b"{bad json", b"\xff\xfe", {"id": None, "sql": None, "key": None}, wrong):
                with self.subTest(action, body=body):
                    res = st.ask("POST", action, body)
                    self.assertLess(res.status, 500, res.body_string)
                    self.assertIsInstance(data(res), dict)

    def test_a_body_that_is_too_big_is_413(self) -> None:
        st = self.studio({"max_json_bytes": 1000})
        res = st.ask("POST", "db/query", {"sql": "SELECT " + "1," * 2000 + "1"})
        self.assertEqual(res.status, 413)

    def test_only_true_and_1_allow_writes_all_and_force(self) -> None:
        st = self.studio()
        Db.connect(":memory:").execute("CREATE TABLE notes (id INTEGER PRIMARY KEY)")
        for value, status in (("true", 422), ("yes", 422), ([True], 422), ({"a": 1}, 422), (2, 422), (1.0, 422), (False, 403), (0, 403), ("0", 403), ("", 403), (None, 403),
                              (True, 200), (1, 500), ("1", 500)):  # fmt: skip
            with self.subTest(value):  # 500: no such table, it is gone by then
                self.assertEqual(st.post("db/query", {"sql": "DROP TABLE notes", "allowWrite": value})[0], status)
        self.assertEqual(st.post("queue/forget", {"all": "yes"}), (422, {"error": '"all" must be true or false'}))
        for action, body, field in (
            ("ui/add", {"name": "Badge"}, "force"), ("ui/install", {"bundle": "{}"}, "force"), ("ui/remote/install", {"file": "x.lynpy"}, "force"),
            ("ui/crud", {"model": "Task"}, "auth"), ("ui/crud", {"model": "Task"}, "virtual"), ("ui/crud", {"model": "Task"}, "force"),
        ):  # fmt: skip
            with self.subTest(action, field=field):
                self.assertEqual(st.post(action, {**body, field: "no"}), (422, {"error": f'"{field}" must be true or false'}))

    def test_the_documented_errors(self) -> None:
        """Each status lyn-php's docs/studio-api.md names, with a reason the page can show."""
        self.users(("Root", "admin"))
        st = self.studio()
        with patch.object(RemoteRegistry, "_fetch", side_effect=AssertionError("GitHub was asked")):
            for action, body, status in (
                ("impersonation/start", {}, 400), ("impersonation/start", {"id": 999}, 404), ("impersonation/start", {"id": []}, 422),
                ("env/reveal", {}, 404), ("env/reveal", {"key": "NOT_THERE"}, 404), ("env/reveal", {"key": ["a"]}, 422),
                ("db/rows?table=nope", None, 404), ("db/query", {}, 400), ("db/query", {"sql": " "}, 400), ("db/query", {"sql": ["SELECT 1"]}, 422),
                ("db/query", {"sql": "DELETE FROM users"}, 403),
                ("queue/retry", {}, 400), ("queue/retry", {"id": 99999}, 404), ("queue/forget", {}, 400), ("queue/forget", {"id": "gone"}, 404),
                ("queue/work", {"maxJobs": "many"}, 422), ("queue/work", {"maxJobs": 2.5}, 422), ("queue/work", {"maxJobs": True}, 422), ("queue/work", {"maxJobs": [3]}, 422),
                ("cache/forget", {}, 422), ("cache/forget", {"key": {"a": 1}}, 422), ("ui/remote/preview", None, 400), ("ui/remote/install", {}, 400),
                ("ui/remote/install", {"file": ["x"]}, 422), ("ui/remote/install", {"file": "x.lynpy", "commit": "main"}, 422), ("ui/remote/install", {"file": "x.lynpy", "commit": 5}, 422),
                ("ui/add", {}, 400), ("ui/add", {"name": ["Badge"]}, 422), ("ui/crud", {}, 400), ("ui/crud", {"model": {"a": 1}}, 422), ("ui/crud", {"model": "Task", "fields": ["title"]}, 422),
                ("ui/export", {}, 400), ("ui/export", {"file": "../x.lynpy"}, 400), ("ui/export", {"file": "ui/none.lynpy"}, 404), ("ui/export", {"file": 5}, 404), ("ui/export", {"file": ["a"]}, 422),
                ("ui/export", {"file": "ui/pages/index.lynpy", "tags": ["a"]}, 422), ("ui/install", {}, 400), ("ui/install", {"bundle": {"name": "X"}}, 422),
                ("nothing", None, 404), ("nothing", {}, 404),
            ):  # fmt: skip
                with self.subTest(action, body=body):
                    res = st.ask("GET" if body is None else "POST", action, body)
                    self.assertEqual((res.status, isinstance(data(res).get("error"), str)), (status, True), res.body_string)
        for action in self.ACTIONS:  # those that take no fields too
            for body in ("[]", "[1]", "null", '"text"', "5", "true"):
                with self.subTest(action, body=body):
                    self.assertEqual(st.post(action, body.encode()), (400, {"error": "Send a JSON object"}))
            for body in (b"{bad", b"\xff\xfe", b"[" * 70 + b"]" * 70, b"{\"a\": NaN}"):
                with self.subTest(action, body=body):
                    status, out = st.post(action, body)
                    self.assertEqual((status, out["error"].startswith("Invalid JSON payload")), (400, True), out)
        self.assertEqual(st.post("queue/work", b" ")[0], 200)
        self.assertEqual(Db.table("users").count(), 1)


class DatabaseTest(StudioCase):
    def test_no_database(self) -> None:
        st = self.studio()
        self.assertEqual(st.get("db/tables"), {"connected": False, "tables": []})
        self.assertEqual(st.get("migrations"), {"connected": False, "migrations": []})
        self.assertEqual(st.get("impersonation")["accounts"], [])
        self.assertEqual(st.get("ui/catalog")["tables"], [])
        for action, body in (("db/query", {"sql": "SELECT 1"}), ("migrations/run", {}), ("migrations/rollback", {}), ("ui/crud", {"model": "Task"})):
            self.assertEqual(st.post(action, body), (400, {"error": "Database is not connected"}))
        self.assertEqual(st.ask("GET", "db/rows?table=x").status, 400)
        over = st.get("overview")
        self.assertEqual((over["dbConnected"], over["dbDriver"], over["tablesCount"]), (False, None, 0))

    def test_a_database_that_cannot_be_reached(self) -> None:
        st = self.studio()

        def broken() -> Any:
            raise ConnectionError("no such host")

        Db.register(broken)
        self.assertEqual((st.ask("GET", "db/tables").status, st.get("db/tables")), (500, {"error": "no such host"}))
        self.assertEqual(st.get("overview")["dbDriver"], None)
        self.assertEqual(st.get("ui/catalog")["tables"], [])

    def test_a_driver_lyn_does_not_know(self) -> None:
        """Its columns come from the cursor, without their types."""
        native = sqlite3.connect(":memory:")
        self.addCleanup(native.close)
        native.execute('CREATE TABLE "order-items" ("two words" TEXT, id INTEGER)')
        conn = Connection(native=type("Wrapper", (), {"cursor": native.cursor, "commit": native.commit, "rollback": native.rollback})())
        conn.execute('INSERT INTO "order-items" VALUES (?, ?)', ("x", 1))
        cols = table_reader.columns(conn, "order-items")
        unknown = {"type": "", "nullable": True, "default": None, "pk": False}
        self.assertEqual(cols, [{"name": "two words", **unknown}, {"name": "id", **unknown}])
        self.assertEqual(table_reader.count(conn, "order-items"), 1)
        self.assertEqual(table_reader.rows(conn, "order-items", cols, 5, 0), [{"two words": "x", "id": 1}])
        conn.execute('INSERT INTO "order-items" VALUES (?, ?)', ("a", 2))
        self.assertEqual([r["id"] for r in table_reader.rows(conn, "order-items", cols, 5, 0)], [2, 1])  # the newest first
        with self.assertRaises(sqlite3.OperationalError):
            table_reader.columns(conn, "missing")

    def test_what_is_told_of_a_column(self) -> None:
        st = self.studio()
        Db.connect(":memory:").execute("CREATE TABLE lines (shop INTEGER, n INTEGER NOT NULL, title TEXT DEFAULT 'none', PRIMARY KEY (shop, n))")
        self.assertEqual(st.get("db/tables")["tables"][0]["columns"], [
            {"name": "shop", "type": "INTEGER", "nullable": True, "default": None, "pk": True},
            {"name": "n", "type": "INTEGER", "nullable": False, "default": None, "pk": True},
            {"name": "title", "type": "TEXT", "nullable": True, "default": "'none'", "pk": False},
        ])
        self.assertEqual(st.get("db/rows?table=lines")["columns"], st.get("db/tables")["tables"][0]["columns"])

    def test_tables_and_columns_of_any_name(self) -> None:
        st = self.studio()
        db = Db.connect(":memory:")
        for i, name in enumerate(ODD_NAMES):
            quoted = table_reader.quote(name, "sqlite")
            db.execute(f"CREATE TABLE {quoted} ({quoted} TEXT, n INTEGER)")
            for n in range(i % 3):
                db.execute(f"INSERT INTO {quoted} VALUES (?, ?)", [name, n])
        found = {t["name"]: t for t in st.get("db/tables")["tables"]}
        self.assertEqual(sorted(found), sorted(ODD_NAMES))
        for i, name in enumerate(ODD_NAMES):
            with self.subTest(name):
                self.assertEqual((found[name]["rows"], [c["name"] for c in found[name]["columns"]]), (i % 3, [name, "n"]))
                res = st.ask("GET", "db/rows?table=" + "".join(f"%{b:02X}" for b in name.encode()))
                self.assertEqual((res.status, [r[name] for r in data(res)["items"]]), (200, [name] * (i % 3)))
        self.assertEqual(st.ask("GET", "db/rows?table=nope").status, 404)
        self.assertEqual(st.ask("GET", "db/rows").status, 404)
        self.assertEqual(st.ask("GET", "db/rows?table=select%22%3B%20DROP%20TABLE%20a").status, 404)

    def test_one_table_that_cannot_be_read_leaves_the_others(self) -> None:
        st = self.studio()
        db = Db.connect(":memory:")
        db.execute("CREATE TABLE a (id INTEGER)")
        db.execute("CREATE TABLE b (id INTEGER)")
        real = table_reader.count
        with patch.object(table_reader, "count", lambda c, t: real(c, t) if t == "b" else (_ for _ in ()).throw(sqlite3.OperationalError("no such module: x"))):
            out = st.get("db/tables")
        self.assertEqual((out["connected"], [(t["name"], t["rows"], t.get("error")) for t in out["tables"]]),
                         (True, [("a", None, "no such module: x"), ("b", 0, None)]))  # fmt: skip

    def test_values_of_every_kind(self) -> None:
        st = self.studio()
        db = Db.connect(":memory:")
        db.execute("CREATE TABLE odd (n INTEGER, f REAL, t TEXT, b BLOB, password TEXT)")  # (no primary key)
        db.execute("INSERT INTO odd VALUES (?, ?, ?, ?, ?)", [BIG, 1e999, "é\0</script>\n\"'\U0001f600", b"\xff\x00", "hunter2"])
        db.execute("INSERT INTO odd VALUES (NULL, NULL, CAST(x'41ff42' AS TEXT), NULL, NULL)")
        page = st.get("db/rows?table=odd")
        self.assertEqual(page["items"], [
            {"n": str(BIG), "f": "inf", "t": "é\0</script>\n\"'\U0001f600", "b": "(2 bytes)", "password": "••••••••"},
            {"n": None, "f": None, "t": "A\ufffdB", "b": None, "password": None},
        ])  # fmt: skip
        self.assertEqual((page["total"], page["lastPage"], page["hasMore"], page["page"]), (2, 1, False, 1))
        rows = st.post("db/query", {"sql": "SELECT n, f, t FROM odd"})[1]["rows"]
        self.assertEqual([(r["n"], r["t"][:2]) for r in rows], [(str(BIG), "é\0"), (None, "A\ufffd")])
        # and text is strict again for the app
        with self.assertRaises(sqlite3.OperationalError):
            db.query("SELECT t FROM odd")

    def test_pages_of_rows(self) -> None:
        st = self.studio()
        db = Db.connect(":memory:")
        db.execute("CREATE TABLE notes (Id INTEGER PRIMARY KEY, body TEXT)")
        self.assertEqual((st.get("db/rows?table=notes")["items"], st.get("db/rows?table=notes")["total"]), ([], 0))
        db.execute("WITH RECURSIVE t(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM t WHERE n < 260) INSERT INTO notes SELECT n, 'b' || n FROM t")
        first = st.get("db/rows?table=notes")
        self.assertEqual((len(first["items"]), first["items"][0]["Id"], first["total"], first["lastPage"], first["hasMore"], first["perPage"]), (25, 260, 260, 11, True, 25))
        for query, page, per, count in (("page=11", 11, 25, 10), ("page=99", 11, 25, 10), ("page=0", 1, 25, 25), ("page=-1", 1, 25, 25), ("page=x", 1, 25, 25),
                                        ("page=" + "9" * 30, 1, 25, 25), ("perPage=1000", 1, 100, 100), ("perPage=0", 1, 1, 1), ("page=%C2%B2", 1, 25, 25)):  # fmt: skip
            with self.subTest(query):
                got = st.get(f"db/rows?table=notes&{query}")
                self.assertEqual((got["page"], got["perPage"], len(got["items"])), (page, per, count))

    def test_query_results(self) -> None:
        st = self.studio()
        db = Db.connect(":memory:")
        db.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT)")
        many = "WITH RECURSIVE t(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM t WHERE n < 260) SELECT n FROM t"
        status, out = st.post("db/query", {"sql": many})
        self.assertEqual((status, out["type"], out["count"], out["rows"]), (200, "select", 260, [{"n": n} for n in range(1, 201)]))
        self.assertIsInstance(out["durationMs"], float)
        self.assertEqual(st.post("db/query", {"sql": "INSERT INTO notes (body) VALUES ('a'), ('b')", "allowWrite": True})[1]["affected"], 2)
        self.assertEqual(st.post("db/query", {"sql": "SELECT nope FROM notes"}), (500, {"error": "no such column: nope"}))
        for empty in ("", "  \n", None):
            self.assertEqual(st.post("db/query", {"sql": empty}), (400, {"error": "SQL query is required"}))


class SqlGuardTest(StudioCase):
    READS = {
        "sqlite": ("SELECT 1", " select 1 ; ", "SELECT 'a;b' -- x", "/* a */ SELECT 1", "VALUES (1)", "EXPLAIN SELECT 1", "PRAGMA user_version", "PRAGMA table_info(notes)",
                   "PRAGMA main.index_list('notes')", "SELECT \"delete\" FROM notes", "SELECT [insert] FROM notes", "WITH x AS (SELECT 1) SELECT * FROM x", "SELECT 'it''s; DROP TABLE x'"),
        "postgres": ("SELECT 1", "SHOW search_path", "SELECT data->>'a' FROM t", "EXPLAIN SELECT 1"),
        "mysql": ("SELECT 1", "SHOW CREATE TABLE notes", "DESCRIBE notes", "SELECT `drop` FROM t", "SELECT 1 -- x"),
    }  # fmt: skip
    WRITES = {
        "sqlite": ("DELETE FROM notes", "SELECT 1; DELETE FROM notes", "WITH x AS (SELECT 1) DELETE FROM notes", "EXPLAIN DELETE FROM notes", "PRAGMA user_version = 5",
                   "PRAGMA user_version(5)", "PRAGMA journal_mode(DELETE)", "PRAGMA writable_schema", "PRAGMA", "ATTACH 'x.db' AS y", "VACUUM INTO '/tmp/x'", "SELECT load_extension('x')",
                   "SELECT \"load_extension\" ('x')", "SELECT writefile('/tmp/a', 'b')", "SELECT 1 /* open", "SELECT 'open", "SELECT 1 /* a /* b */ */", "SELECT 1\0", "SELECT 1 -- a\r; DELETE FROM notes",
                   "\ufeffDELETE FROM notes", "SELECT\u00a01", "REPLACE INTO notes VALUES (1)", "BEGIN", "", ";", "1", "SELECT 1.0INTO"),
        "postgres": ("SELECT $$a$$", "SELECT $t$a$t$", "SELECT 1$t$", "SELECT pg_read_file('/etc/passwd')", "SELECT pg_sleep(9)", "SELECT nextval('s')", "SELECT lo_import('/etc/passwd')",
                     "COPY t TO '/tmp/x'", "SELECT 1 INTO t", "SELECT 'a\\' ; DROP TABLE t'", "SELECT set_config('a','b',false)", "SELECT dblink_exec('x')", "SELECT U&'d' UESCAPE '!'"),
        "mysql": ("SELECT 1 # x", "SELECT 1 /*! ; DROP TABLE t */", "SELECT 1 /*+ x */", "SELECT 1 /*M! x */", "SELECT 5--1", "SELECT * FROM t INTO OUTFILE '/tmp/x'", "SHOW TABLES INTO t",
                  "SELECT load_file('/etc/passwd')", "SELECT sleep(9)", "SELECT get_lock('a', 1)", "SELECT 'a\\'b'", "CALL p()"),
    }  # fmt: skip

    def test_what_counts_as_a_read(self) -> None:
        for dialect, statements in self.READS.items():
            for sql in statements:
                with self.subTest(f"{dialect}: {sql}"):
                    self.assertIsNone(sql_guard.problem(sql, dialect))
        for dialect, statements in self.WRITES.items():
            for sql in statements:
                with self.subTest(f"{dialect}: {sql!r}"):
                    self.assertIsNotNone(sql_guard.problem(sql, dialect))

    # The reason tells which rule it was: a statement that one rule misses is often refused by another
    RULES = (
        ("sqlite", "SELECT 1; SELECT 2", "one statement"),
        ("sqlite", "SELECT 1 -- it's 'so'", None),
        ("sqlite", "SELECT 5--1", None),
        ("sqlite", "SELECT 'a\\b'", None),
        ("sqlite", "SELECT a\u00a0INTO t", "not an ordinary one"),
        ("sqlite", "SELECT a\x85INTO t", "not an ordinary one"),
        ("sqlite", "WITH x AS (SELECT 1 AS [a]]) DELETE FROM notes WHERE [a]", "DELETE is not"),
        ("postgres", "SELECT data #> '{a}' FROM t", None),
        ("postgres", "SELECT $1", None),
        ("postgres", "SELECT a$b FROM t", None),
        ("postgres", "SELECT a[nextval('s')] FROM t", "NEXTVAL"),
        ("mysql", "SELECT 1$t, $$ FROM t", None),
        ("mysql", "SELECT sleep, dayinto FROM naps", None),
        ("mysql", "SELECT 1 # x", "# comment"),
        ("mysql", "SELECT 5--1", "arithmetic"),
    )

    def test_which_rule_refuses_a_statement(self) -> None:
        for dialect, sql, why in self.RULES:
            with self.subTest(f"{dialect}: {sql!r}"):
                found = sql_guard.problem(sql, dialect)
                self.assertIsNone(found) if why is None else self.assertIn(why, found or "nothing")

    def test_rows_of_other_drivers(self) -> None:
        class Rows:
            description: Any = None

            def __init__(self, *rows: Any) -> None:
                self.parts = [list(rows), []]

            def fetchmany(self, size: int) -> list[Any]:
                if self.description is None:
                    raise RuntimeError("no result to fetch")
                return self.parts.pop(0)

        self.assertEqual(sql_guard._first_rows(Rows(), 200), ([], 0))  # (SET and the like answer without columns)
        rows = Rows({"id": 1, "name": "Ada"})
        rows.description = [("id",), ("name",)]
        self.assertEqual(sql_guard._first_rows(rows, 200), ([{"id": 1, "name": "Ada"}], 1))

    def test_a_refused_statement_does_not_run(self) -> None:
        st = self.studio()
        db = Db.connect(":memory:")
        db.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY)")
        db.execute("INSERT INTO notes VALUES (1)")
        for sql in self.WRITES["sqlite"]:
            if sql.strip(" ;"):
                self.assertEqual(st.post("db/query", {"sql": sql})[0], 400 if not sql.strip() else 403, sql)
        self.assertEqual(db.table("notes").count(), 1)

    def test_a_write_the_words_miss_still_fails_and_the_app_can_write_after_it(self) -> None:
        for native in (False, True):
            with self.subTest(native=native):
                raw = sqlite3.connect(":memory:", check_same_thread=False)
                conn = Connection(native=raw) if native else Connection(path=":memory:")
                conn.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY)")
                for sql in ("INSERT INTO notes VALUES (1)", "SELECT nope", "not sql"):
                    with self.assertRaises(sqlite3.Error):
                        sql_guard.select(conn, sql)
                conn.execute("INSERT INTO notes VALUES (2)")
                self.assertEqual(sql_guard.select(conn, "SELECT id FROM notes"), ([{"id": 2}], 1))
                # A connection the app made read-only stays so
                conn.query("PRAGMA query_only = ON")
                sql_guard.select(conn, "SELECT 1")
                with self.assertRaises(sqlite3.Error):
                    conn.execute("INSERT INTO notes VALUES (3)")

    def test_a_cancelled_read_gives_the_connection_back_writable(self) -> None:
        conn = Db.connect(":memory:")
        conn.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY)")
        raw = conn._ensure_sqlite()
        threading.Timer(0.2, raw.interrupt).start()
        with self.assertRaises(sqlite3.OperationalError):
            sql_guard.select(conn, "WITH RECURSIVE t(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM t) SELECT MAX(n) FROM t")
        conn.execute("INSERT INTO notes VALUES (1)")
        self.assertEqual(conn.table("notes").count(), 1)

    def test_on_a_server_the_read_runs_in_a_read_only_transaction_that_is_rolled_back(self) -> None:
        said: list[str] = []

        class Cursor:
            description = [("n",)]

            def execute(self, sql: str, params: Any = ()) -> None:
                said.append(sql)
                self.rows = [(1,)]
                if sql == "SELECT boom" or sql == "ROLLBACK" and driver.fails:
                    raise RuntimeError("boom" if sql == "SELECT boom" else "gone")

            rows: list[Any] = []

            def fetchmany(self, size: int) -> list[Any]:
                found, self.rows = self.rows, []
                return found

        class Driver:
            autocommit = False

            def cursor(self) -> Cursor:
                return Cursor()

            def commit(self) -> None:
                said.append("commit")

            fails = False

            def rollback(self) -> None:
                said.append("rollback")
                if self.fails:
                    raise ConnectionError("gone")

        for dialect, autocommit, begin in (("mysql", False, "START TRANSACTION READ ONLY"), ("postgres", True, "BEGIN READ ONLY"),
                                           ("postgres", False, "SET TRANSACTION READ ONLY")):  # fmt: skip
            with self.subTest(dialect, autocommit=autocommit):
                said.clear()
                driver = Driver()
                driver.autocommit = autocommit
                conn = Connection(native=driver, dialect=dialect, paramstyle="format")
                # A driver in autocommit mode ignores rollback(): the statement itself has to end the transaction
                end = "ROLLBACK" if autocommit else "rollback"
                self.assertEqual(sql_guard.select(conn, "SELECT 1"), ([{"n": 1}], 1))
                self.assertEqual(said, [begin, "SELECT 1", end])
                said.clear()
                with self.assertRaises(RuntimeError):
                    sql_guard.select(conn, "SELECT boom")
                self.assertEqual(said[-1], end)
                # The connection is gone: what was wrong first is told
                driver.fails = True
                with self.assertLogs("lyn.db", "WARNING"), self.assertRaisesRegex(RuntimeError, "boom"):
                    sql_guard.select(conn, "SELECT boom")
                driver.fails = False
                # In a transaction of the app's it would write, and take the app's work away at its end
                conn.execute("BEGIN")
                said.clear()
                with self.assertRaisesRegex(Db.Error, "transaction is open"):
                    sql_guard.select(conn, "SELECT 1")
                self.assertEqual(said, [])

    def test_two_columns_of_the_same_name_are_both_shown(self) -> None:
        conn = Db.connect(":memory:")
        self.assertEqual(sql_guard.select(conn, "SELECT 1 AS id, 2 AS name, 3 AS id, 4 AS id"), ([{"id": 1, "name": 2, "id (2)": 3, "id (3)": 4}], 1))

    def test_a_big_table_isn_t_loaded_for_the_rows_that_are_shown(self) -> None:
        conn = Db.connect(":memory:")
        sizes: list[int] = []

        class Rows:
            description = [("n",)]
            left = 1300

            def fetchmany(self, size: int) -> list[Any]:
                sizes.append(size)
                found, self.left = min(self.left, size), max(0, self.left - size)
                return [(1,)] * found

        rows, count = sql_guard._first_rows(Rows(), 200)
        self.assertEqual((len(rows), count, max(sizes)), (200, 1300, 500))
        self.assertEqual(sql_guard.select(conn, "SELECT 1 WHERE 0"), ([], 0))

    def test_a_statement_that_never_ends_is_stopped_and_what_the_app_writes_next_is_there(self) -> None:
        st = self.studio()
        path = os.path.join(self.root, "app.sqlite3")
        db = Db.connect(path)
        db.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY)")
        endless = "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n) SELECT i FROM n WHERE i < 0"
        other = sqlite3.connect(path)
        self.addCleanup(other.close)
        with patch.object(sql_guard, "LIMIT", 0.2):
            for number, sql in enumerate((endless, f"INSERT INTO notes {endless}")):
                status, out = st.post("db/query", {"sql": sql, "allowWrite": True})
                self.assertEqual((status, "took longer than 0.2 seconds" in out["error"], db.in_transaction()), (500, True, False), out)
                db.table("notes").insert({"id": number})
                self.assertEqual(other.execute("SELECT count(*) FROM notes").fetchone()[0], number + 1)
        # What the app does afterwards isn't stopped
        self.assertEqual(db.query("WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n LIMIT 100000) SELECT max(i) AS m FROM n"), [{"m": 100000}])
        self.assertEqual(st.post("db/query", {"sql": "SELECT nothing FROM notes"})[0], 500)

    def test_what_would_change_the_app_s_connection_is_refused(self) -> None:
        st = self.studio()
        db = Db.connect(os.path.join(self.root, "app.sqlite3"), foreign_keys=True)
        db.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY)")
        for sql in ("BEGIN", "begin immediate", " -- x\n SAVEPOINT a", "/* a */ COMMIT", "END", "ROLLBACK", "RELEASE a", "PRAGMA foreign_keys = OFF", "PRAGMA main.query_only = 1",
                    "PRAGMA case_sensitive_like(1)", "ATTACH ':memory:' AS other", "BEGIN /* open", "; BEGIN"):  # fmt: skip
            with self.subTest(sql):
                status, out = st.post("db/query", {"sql": sql, "allowWrite": True})
                self.assertEqual((status, "changes the connection" in out["error"], db.in_transaction()), (422, True, False), out)
        self.assertEqual(st.post("db/query", {"sql": "PRAGMA user_version = 7", "allowWrite": True})[0], 200)
        self.assertEqual(db.query("PRAGMA user_version"), [{"user_version": 7}])
        for sql in ("SET autocommit = 0", "START TRANSACTION", "LOCK TABLES t WRITE", "USE other"):
            self.assertIsNotNone(sql_guard.connection_problem(sql, "mysql"), sql)
        self.assertIn("foreign_keys", sql_guard.connection_problem("PRAGMA main.foreign_keys = 0", "sqlite") or "")
        for sql in ("UPDATE t SET a = 1", "INSERT INTO t VALUES ('BEGIN')", "PRAGMA main.user_version = 5", ""):
            self.assertIsNone(sql_guard.connection_problem(sql, "mysql"), sql)
        db.table("notes").insert({"id": 1})
        other = sqlite3.connect(os.path.join(self.root, "app.sqlite3"))
        self.addCleanup(other.close)
        self.assertEqual(other.execute("SELECT count(*) FROM notes").fetchone(), (1,))


class ImpersonationTest(StudioCase):
    def test_start_and_stop(self) -> None:
        self.users(("Root", "admin"), ("Mia", "member"))
        st = self.studio()
        state = st.get("impersonation")
        self.assertEqual((state["currentUser"], state["isImpersonating"], state["impersonatorId"]), (None, False, None))
        self.assertEqual([(a["id"], a["name"]) for a in state["accounts"]], [(1, "Root"), (2, "Mia")])
        self.assertNotIn("tok-", json.dumps(state))
        self.assertNotIn("pbkdf2", json.dumps(state))
        self.assertEqual(st.post("impersonation/start", {"id": "2"})[1]["currentUser"]["name"], "Mia")
        self.assertEqual(st.get("impersonation")["impersonatorId"], None)  # a guest started it
        self.assertEqual(st.get("impersonation")["isImpersonating"], True)
        st.post("impersonation/stop")
        self.assertEqual((st.get("impersonation")["currentUser"], st.get("impersonation")["isImpersonating"]), (None, False))

    def test_back_to_who_it_was(self) -> None:
        self.users(("Root", "admin"), ("Mia", "member"), ("Sam", "member"))
        st = self.studio()
        st.cookie = f"{Auth.session_cookie_name()}={Auth.encode_session({'id': 1, '_ref': 1})}"
        st.post("impersonation/start", {"email": "MIA@x.io"})
        st.post("impersonation/start", {"id": 3})
        state = st.get("impersonation")
        self.assertEqual((state["currentUser"]["name"], state["isImpersonating"], state["impersonatorId"]), ("Sam", True, 1))
        self.assertEqual(state["currentUser"]["api_token"], "••••••••")
        st.post("impersonation/stop")
        state = st.get("impersonation")
        self.assertEqual((state["currentUser"]["name"], state["isImpersonating"], state["impersonatorId"]), ("Root", False, None))

    def test_an_account_that_is_not_there_leaves_the_session_alone(self) -> None:
        self.users(("Root", "admin"), ("Mia", "member"))
        st = self.studio()
        st.post("impersonation/start", {"id": 2})
        before = st.cookie
        for body, status in (({"id": 99}, 404), ({"id": "007"}, 404), ({"id": "1 OR 1=1"}, 404), ({"id": BIG * 10**9}, 404), ({"id": True}, 422), ({"id": 2.0}, 422),
                             ({"id": ["1"]}, 422), ({"id": "\0"}, 404), ({"email": "no@x.io"}, 404), ({"id": "", "email": " "}, 400), ({"email": ["x"]}, 422), ({}, 400)):  # fmt: skip
            with self.subTest(body):
                status_now, out = st.post("impersonation/start", body)
                self.assertEqual((status_now, "error" in out), (status, True))
                self.assertEqual((st.cookie, st.get("impersonation")["currentUser"]["name"]), (before, "Mia"))
        with self.assertRaisesRegex(LynError, "no account"):
            Auth.impersonate(99)

    def test_an_app_that_decides_itself_who_is_signed_in(self) -> None:
        self.users(("Root", "admin"), ("Mia", "member"))
        root = {"id": 1, "name": "Root", "role": "admin"}
        for own in ("current_user_resolver", "auth_resolver"):
            with self.subTest(own):
                st = self.studio()
                if own == "auth_resolver":
                    st.app.project.config.auth_resolver = lambda request: root
                else:
                    Auth.configure(current_user_resolver=lambda: root)
                self.addCleanup(Auth.configure, current_user_resolver=None)
                status, out = st.post("impersonation/start", {"id": 2})
                self.assertEqual((status, "decides itself" in out["error"], st.cookie), (409, True, ""))
                self.assertEqual(st.post("impersonation/start", {"id": 99})[0], 404)
                Auth.configure(current_user_resolver=None)

    def test_text_ids_and_another_key(self) -> None:
        Db.connect(":memory:").execute("CREATE TABLE people (uid TEXT PRIMARY KEY, email TEXT)")
        for uid in ("0a1b-é", str(BIG), "007"):
            Db.table("people").insert({"uid": uid, "email": f"{uid[:2]}@x.io"})
        Auth.configure(table="people", id_column="uid")
        st = self.studio()
        self.assertEqual([a["id"] for a in st.get("impersonation")["accounts"]], ["007", "0a1b-é", str(BIG)])
        for uid in ("0a1b-é", str(BIG), "007"):
            shown = st.post("impersonation/start", {"id": uid})[1]["currentUser"]
            self.assertEqual((shown["uid"], shown["id"]), (uid, uid))
        call(st.app, "GET", "/", {"cookie": st.cookie})
        self.assertEqual(st.get("profiler")["entries"][0]["context"]["user"], {"id": "007", "email": "00@x.io"})
        self.assertEqual(st.post("impersonation/start", {"id": 7})[0], 404)

    def test_more_accounts_than_the_list_shows(self) -> None:
        self.users(*[(f"U{n}", "member") for n in range(130)])
        st = self.studio()
        self.assertEqual(len(st.get("impersonation")["accounts"]), 50)
        self.assertEqual(st.post("impersonation/start", {"id": 130})[1]["currentUser"]["name"], "U129")

    def test_an_app_without_a_users_table(self) -> None:
        st = self.studio()
        self.assertEqual(st.post("impersonation/start", {"id": 5})[0], 404)
        seen: list[Any] = []

        def view(req: Request) -> Any:
            Auth.impersonate(5)
            seen.append((Auth.user(), Auth.is_impersonating()))
            Auth.stop_impersonating()
            seen.append((Auth.user(), Auth.is_impersonating()))

        with Auth.request_scope(Request.build(path="/")):
            view(Request.build(path="/"))
        self.assertEqual(seen, [({"id": 5}, True), (None, False)])


class QueueTest(StudioCase):
    def store(self, kind: str) -> None:
        if kind == "folder":
            Queue.use_directory(self.folder())
        elif kind == "database":
            Db.connect(":memory:")
            Queue.use_database()

    def fail_one(self, name: str = "mail") -> str:
        def handler(payload: Any, job: Any) -> None:
            job.progress(40, "half")
            raise KeyError("no such address")

        Queue.define(name, handler, max_attempts=1)
        job = Queue.dispatch(name, {"to": "a@x.io", "big": BIG, "password": "x"})
        Queue.work_next()
        return job

    def test_no_queue_used(self) -> None:
        out = self.studio().get("queue")
        self.assertEqual((out["connected"], out["jobs"], out["failed"], out["progress"]), (True, [], [], []))
        self.assertEqual(out["stats"], {"pending": 0, "delayed": 0, "reserved": 0, "failed": 0, "queues": {"default": 0}})

    def test_shapes_with_every_store(self) -> None:
        for kind in ("memory", "folder", "database"):
            with self.subTest(kind):
                self.reset()
                self.store(kind)
                started = time.time()
                failed = self.fail_one()
                waiting = Queue.dispatch("later", {"n": 1}, delay=3600, unique_key="k", priority=5)
                out = self.studio().get("queue")
                self.assertEqual(out["stats"], {"pending": 0, "delayed": 1, "reserved": 0, "failed": 1, "queues": {"default": 1}})
                job, dead = out["jobs"][0], out["failed"][0]
                self.assertEqual((job["jobId"], job["name"], job["priority"], job["uniqueKey"], job["attempts"]), (waiting, "later", 5, "k", 0))
                self.assertEqual((dead["jobId"], dead["exception_class"], dead["error_message"]), (failed, "KeyError", "'no such address'"))
                self.assertEqual(json.loads(dead["payload"])["to"], "a@x.io")
                for number in (job["availableAt"], job["createdAt"], dead["failed_at"], *(p["updatedAt"] for p in out["progress"])):
                    self.assertIs(type(number), int)
                self.assertGreaterEqual(dead["failed_at"], int(started))
                self.assertGreater(job["availableAt"], started + 3000)
                self.assertEqual({p["jobId"]: p["status"] for p in out["progress"]}, {failed: "failed", waiting: "queued"})

    def test_when_a_job_last_changed(self) -> None:
        with patch("lyn.queue.time.time", lambda: clock[0]):
            clock = [1000.0]
            manager = Queue.manager()
            seen: list[float] = []

            def slow(payload: Any, job: Any) -> None:
                clock[0] = 1050.0
                job.progress(50)
                seen.append(manager.updated_at(manager.records()[0]))
                clock[0] = 1060.0
                if job.attempts == 1:
                    raise ValueError("again")

            Queue.define("slow", slow, max_attempts=2, lease_seconds=30)
            Queue.dispatch("slow")
            self.assertEqual(manager.updated_at(manager.records()[0]), 1000)
            Queue.work_next()
            self.assertEqual((seen, manager.updated_at(manager.records()[0])), ([1050], 1060))  # waits to be tried again
            clock[0] = 1100.0
            Queue.work_next()
            self.assertEqual((manager.records()[0]["status"], manager.updated_at(manager.records()[0])), ("completed", 1060))

    def test_ids_go_back_as_they_came(self) -> None:
        for kind in ("memory", "database"):
            with self.subTest(kind):
                self.reset()
                self.store(kind)
                first, second = self.fail_one(), self.fail_one()
                st = self.studio()
                self.assertEqual({f["id"] for f in st.get("queue")["failed"]}, {first, second})
                status, out = st.post("queue/retry", {"id": first})
                self.assertEqual((status, out["retried"], out["jobId"], out["stats"]["failed"], out["stats"]["pending"]), (200, 1, first, 1, 1))
                self.assertEqual(st.post("queue/forget", {"id": second})[1]["removed"], 1)
                self.assertEqual(st.post("queue/forget", {"id": second})[0], 404)

    def test_ids_that_are_none(self) -> None:
        self.fail_one()
        st = self.studio()
        for body, status in (({}, 400), ({"id": None}, 400), ({"id": ""}, 400), ({"id": True}, 422), ({"id": [1]}, 422), ({"id": 1.5}, 422),
                             ({"id": "nope"}, 404), ({"id": 0}, 404), ({"id": BIG}, 404), ({"id": "../../etc/passwd"}, 404)):  # fmt: skip
            for action in ("queue/retry", "queue/forget"):
                with self.subTest(action, body=body):
                    self.assertEqual(st.post(action, body)[0], status)
        self.assertEqual(st.get("queue")["stats"]["failed"], 1)

    def test_all_at_once_and_the_worker(self) -> None:
        for _ in range(3):
            self.fail_one()
        st = self.studio()
        self.assertEqual(st.post("queue/retry", {"all": True})[1]["retried"], 3)
        Queue.define("mail", lambda payload, job: "sent", max_attempts=1)
        self.assertEqual(st.post("queue/work", {"maxJobs": 2})[1]["processed"], 2)
        self.assertEqual(st.post("queue/work", {"maxJobs": "0"})[1]["processed"], 1)  # at least one, at most 100
        self.fail_one()
        self.assertEqual(st.post("queue/forget", {"all": True})[1]["removed"], 1)

    def test_two_retries_at_once_queue_a_job_once(self) -> None:
        for kind in ("memory", "folder", "database"):
            with self.subTest(kind):
                self.reset()
                self.store(kind)
                job = self.fail_one()
                st = self.studio()
                out = together(*[lambda: st.post("queue/retry", {"id": job})] * 4)
                self.assertEqual(sum(o[1].get("retried", 0) for o in out), 1, out)

    def test_a_retry_does_not_touch_a_job_that_runs_again_already(self) -> None:
        self.store("database")
        job = self.fail_one()
        manager = Queue.manager()
        stale = [r for r in manager.records() if r["id"] == job]
        self.assertEqual(Queue.retry_failed(job), 1)
        with patch.object(manager, "_records", lambda: [dict(stale[0])]):  # read before the retry above
            self.assertEqual((Queue.retry_failed(job), Queue.forget_failed(job)), (0, 0))
        self.assertEqual([r["status"] for r in manager.records()], ["queued"])

    def test_a_retry_of_work_that_was_dispatched_again(self) -> None:
        self.store("database")
        Queue.define("sync", lambda p, j: 1 / 0, max_attempts=1)
        old = Queue.dispatch("sync", unique_key="nightly")
        Queue.work_next()
        manager = Queue.manager()
        real = manager._with_key
        Queue.dispatch("sync", unique_key="nightly")
        self.assertEqual(Queue.retry_failed(old), 0)
        answers = iter([None])
        with patch.object(manager, "_with_key", lambda key: next(answers, real(key))):  # dispatched between look and write
            self.assertEqual(Queue.retry_failed(old), 0)
        with patch.object(manager, "_with_key", lambda key: None), self.assertRaises(sqlite3.IntegrityError):
            Queue.retry_failed(old)

    def test_a_jobs_table_of_an_older_version(self) -> None:
        self.store("database")
        self.fail_one()
        db = Db.connection()
        db.execute("ALTER TABLE _lyn_jobs DROP COLUMN error_class") if sqlite3.sqlite_version_info >= (3, 35) else self.skipTest("old SQLite")
        Queue.reset()
        Queue.use_database()
        self.fail_one()
        self.assertEqual([f["exception_class"] for f in self.studio().get("queue")["failed"]], ["KeyError", ""])  # (the column is added)

    def test_a_jobs_table_that_can_t_be_changed(self) -> None:
        self.store("database")
        self.fail_one()
        db = Db.connection()
        db.execute("ALTER TABLE _lyn_jobs DROP COLUMN error_class") if sqlite3.sqlite_version_info >= (3, 35) else self.skipTest("old SQLite")
        real = db.execute

        def refuses(sql: str, params: Any = ()) -> int:
            if sql.startswith("ALTER"):
                raise sqlite3.OperationalError("permission denied")
            return real(sql, params)

        Queue.reset()
        Queue.use_database()
        with db.transaction():  # (a server would commit it)
            self.assertFalse(Queue.manager()._add_error_class(db))
        with patch.object(db, "execute", refuses), self.assertLogs("lyn", "WARNING"):
            self.fail_one()
        self.assertEqual([f["exception_class"] for f in self.studio().get("queue")["failed"]], ["", ""])
        # Two processes at once: the second one finds it made
        Queue.manager()._add_error_class(db)
        self.assertTrue(Queue.manager()._add_error_class(db))
        self.assertTrue(Queue.manager()._told_of_errors(db))

    def test_the_lists_are_the_newest_ones(self) -> None:
        for kind in ("memory", "database"):
            with self.subTest(kind):
                self.reset()
                self.store(kind)
                Queue.define("bad", lambda payload, job: 1 / 0, max_attempts=1)
                Queue.define("good", lambda payload, job: payload)
                late, early = Queue.dispatch("bad", 1, delay=5), Queue.dispatch("bad", 2)
                Queue.work_next()
                with patch("lyn.queue.time.time", lambda now=time.time() + 6: now):
                    Queue.work_next()  # dispatched first, failed last
                for n in range(60):
                    Queue.dispatch("good", n, delay=0 if n else 500)
                out = self.studio().get("queue")
                self.assertEqual([f["id"] for f in out["failed"]], [late, early])
                self.assertEqual((len(out["jobs"]), len(out["progress"]), out["jobs"][0]["payload"], out["progress"][0]["jobId"]), (50, 25, 0, Queue.manager().records()[-1]["id"]))
                self.assertEqual(out["stats"], {"pending": 59, "delayed": 1, "reserved": 0, "failed": 2, "queues": {"default": 60}})

    def test_what_the_queue_s_actions_are_given(self) -> None:
        self.store("memory")
        job = self.fail_one()
        waits = Queue.dispatch("sync", delay=500)
        st = self.studio()
        for action in ("retry", "forget"):
            for body, status in (({}, 400), ({"id": ""}, 400), ({"id": 0}, 404), ({"id": "nope"}, 404), ({"id": waits}, 404), ({"id": [job]}, 422)):
                self.assertEqual(st.post(f"queue/{action}", body)[0], status, (action, body))
        self.assertEqual(st.post("queue/work", {"queue": ["default"]})[0], 422)
        ready = Queue.dispatch("sync")
        self.assertEqual(st.post("queue/work", {"queue": "mails"})[1]["processed"], 0)
        self.assertEqual({r["id"]: r["status"] for r in Queue.manager().records()}[ready], "queued")
        self.assertEqual(st.post("queue/work", {"queue": "default"})[1]["processed"], 1)

    def test_a_queue_whose_database_isn_t_there(self) -> None:
        Queue.use_database("jobs")
        st = self.studio()
        for action, body in (("work", {"maxJobs": "x"}), ("retry", {}), ("forget", {"id": []})):  # (before the fields are looked at)
            self.assertEqual(st.post(f"queue/{action}", body), (400, {"error": "Database is not connected"}))
        self.assertEqual(st.get("queue")["connected"], False)
        Queue.reset()  # in memory it needs none
        self.assertEqual([st.post(f"queue/{action}", {"all": True})[0] for action in ("work", "retry", "forget")], [200] * 3)


class CacheTest(StudioCase):
    def test_keys_never_values(self) -> None:
        st = self.studio()
        self.assertEqual((st.get("cache")["entries"], st.get("cache")["listed"]), ([], True))
        for store in (None, FileStore(self.folder())):
            if store is not None:
                Cache.use(store)
            for key in ("a", 'é "x" </script>\n\0', "page:/x?token=1"):
                Cache.put(key, "secret-value", ttl=60)
            out = st.get("cache")
            self.assertEqual((sorted(e["key"] for e in out["entries"]), out["error"]), (["a", 'page:/x?token=1', 'é "x" </script>\n\0'], None))
            self.assertNotIn("secret-value", json.dumps(out))
            self.assertIs(type(out["now"]), int)
            self.assertEqual(st.post("cache/forget", {"key": 'é "x" </script>\n\0'}), (200, {"ok": True}))
            self.assertEqual(st.post("cache/forget", {"key": "nope"}), (200, {"ok": True}))  # gone, as asked
            self.assertEqual(st.post("cache/flush"), (200, {"ok": True}))
            self.assertEqual(st.get("cache")["entries"], [])
        Cache.put("5", 1)
        self.assertEqual((st.post("cache/forget", {"key": 5}), Cache.get("5")), ((200, {"ok": True}), None))
        for bad in ({}, {"key": ""}, {"key": ["5"]}, {"key": None}):
            self.assertEqual(st.post("cache/forget", bad)[0], 422)

    def test_a_store_that_cannot_list_or_fails(self) -> None:
        st = self.studio()

        class Other:
            def get(self, key: str) -> Any:
                return None

        Cache.use(Other())
        out = st.get("cache")
        self.assertEqual((out["store"], out["listed"], out["entries"], out["error"]), ("Other", False, [], None))

        class Broken(Other):
            def entries(self, limit: int) -> Any:
                raise ConnectionError("redis is down")

        Cache.use(Broken())
        out = st.get("cache")
        self.assertEqual((out["listed"], out["entries"], out["error"]), (True, [], "redis is down"))


class EnvTest(StudioCase):
    def test_secrets_come_masked_and_only_dotenv_values_are_revealed(self) -> None:
        self.write(".env", '\ufeffAPP_NAME="Shop é"\r\nSTRIPE_KEY=sk_live_abcdefghijklmnop\r\nPIN_TOKEN=1234\r\nEMPTY_KEY=\r\n')
        with patch.dict(os.environ, {"LYN_OUTSIDE_SECRET": "from-the-shell-1234", "HOME_SWEET": "x"}):
            Env.load(os.path.join(self.root, ".env"))
            st = self.studio()
            rows = {r["key"]: r for r in st.get("overview")["env"]}
            self.assertEqual(rows["APP_NAME"], {"key": "APP_NAME", "value": "Shop é", "masked": False, "fromFile": True})
            self.assertEqual((rows["STRIPE_KEY"]["value"], rows["STRIPE_KEY"]["masked"]), ("sk_l••••••••mnop", True))
            self.assertEqual((rows["PIN_TOKEN"]["value"], rows["EMPTY_KEY"]["value"]), ("••••••••", "•••••••• (redacted)"))
            self.assertEqual((rows["LYN_OUTSIDE_SECRET"]["fromFile"], "from-the-shell-1234" in json.dumps(rows)), (False, False))
            self.assertNotIn("HOME_SWEET", rows)
            self.assertEqual(st.post("env/reveal", {"key": "STRIPE_KEY"}), (200, {"key": "STRIPE_KEY", "value": "sk_live_abcdefghijklmnop"}))
            for key in ("LYN_OUTSIDE_SECRET", "HOME_SWEET", "PATH", "", None, 5, "stripe_key"):
                self.assertEqual(st.post("env/reveal", {"key": key})[0], 404)
            self.assertEqual(st.post("env/reveal", {"key": ["STRIPE_KEY"]})[0], 422)
            self.assertEqual(st.ask("GET", "env/reveal").status, 405)
            self.assertEqual(st.ask("POST", "env/reveal", {"key": "STRIPE_KEY"}, origin="https://evil.example").status, 404)

    def test_no_env_file(self) -> None:
        self.assertEqual([r for r in self.studio().get("overview")["env"] if r["fromFile"]], [])


class MigrationsTest(StudioCase):
    FILES = {
        "database/migrations/001_notes.py": "import time\n\n\ndef up(schema, db):\n    time.sleep(0.05)\n    schema.create('notes', lambda t: (t.id(), t.string('body')))\n\n\ndef down(schema, db):\n    schema.drop('notes')\n",
        "database/migrations/002_more.sql": "\ufeffCREATE TABLE more (id INTEGER);\r\nINSERT INTO more VALUES (1);\r\n-- down\r\nDROP TABLE more;\r\n",
    }  # fmt: skip

    def test_run_and_roll_back(self) -> None:
        Db.connect(":memory:")
        st = self.studio(files=self.FILES)
        listed = st.get("migrations")
        self.assertEqual([(m["migration"], m["status"], m["batch"], m["ran_at"]) for m in listed["migrations"]],
                         [("001_notes", "pending", None, None), ("002_more", "pending", None, None)])  # fmt: skip
        self.assertEqual(Db.connection().tables(), [])  # looking made nothing
        status, out = st.post("migrations/run")
        self.assertEqual((status, out["applied"], {m["status"] for m in out["migrations"]}), (200, ["001_notes", "002_more"], {"ran"}))
        self.assertEqual(st.post("migrations/run")[1]["applied"], [])
        self.assertEqual(Db.table("more").count(), 1)
        self.assertEqual(st.post("migrations/rollback")[1]["rolledBack"], ["002_more", "001_notes"])
        self.assertEqual(st.post("migrations/rollback")[1]["rolledBack"], [])
        self.assertEqual(Db.connection().tables(), ["_lyn_migrations"])

    def test_twice_at_once(self) -> None:
        Db.connect(":memory:")
        st = self.studio(files=self.FILES)
        out = together(*[lambda: st.post("migrations/run")] * 3)
        self.assertEqual([o[0] for o in out], [200] * 3, out)
        self.assertEqual(sorted(n for o in out for n in o[1]["applied"]), ["001_notes", "002_more"])
        out = together(*[lambda: st.post("migrations/rollback")] * 2)
        self.assertEqual(sorted(n for o in out for n in o[1]["rolledBack"]), ["001_notes", "002_more"])

    def test_two_processes_at_once(self) -> None:
        for rel, text in self.FILES.items():
            self.write(rel, text)
        path, folder = os.path.join(self.root, "app.sqlite"), os.path.join(self.root, "database", "migrations")
        Migrator(Connection(path=path)).status(folder)
        out = together(*[lambda: Migrator(Connection(path=path)).run_dir(folder)] * 3)
        self.assertEqual(sorted(n for o in out for n in o), ["001_notes", "002_more"], out)
        out = together(*[lambda: Migrator(Connection(path=path)).rollback(folder)] * 2)
        self.assertEqual(sorted(n for o in out for n in o), ["001_notes", "002_more"], out)

    def test_another_process_came_first(self) -> None:
        """Between the list of what ran and the transaction of one migration another process may have done or undone it."""
        for rel, text in self.FILES.items():
            self.write(rel, text)
        db, folder = Connection(path=os.path.join(self.root, "app.sqlite")), os.path.join(self.root, "database", "migrations")
        with patch.object(Migrator, "_applied", lambda _self, _name: True):
            self.assertEqual((Migrator(db).run_dir(folder), db.tables()), ([], ["_lyn_migrations"]))
        self.assertEqual(Migrator(db).run_dir(folder), ["001_notes", "002_more"])
        with patch.object(Migrator, "_applied", lambda _self, _name: False):
            self.assertEqual((Migrator(db).rollback(folder), len(db.tables())), ([], 3))
        self.assertEqual(Migrator(db).rollback(folder), ["002_more", "001_notes"])

    def test_a_server_holds_its_own_lock(self) -> None:
        said: list[str] = []
        answer: dict[str, Any] = {"got": 1}

        class Server:
            _lock = threading.RLock()
            _is_server = True
            dialect = "postgres"
            breaks = False

            def query(self, sql: str, params: Any = ()) -> list[Any]:
                said.append(sql.split("(")[0])
                if self.breaks and ("unlock" in sql or "RELEASE_LOCK" in sql):
                    raise ConnectionError("gone")
                return []

            def query_one(self, sql: str, params: Any = ()) -> Any:
                self.query(sql)
                return answer

        server = Server()
        for dialect, lock, unlock in (("postgres", "SELECT pg_try_advisory_lock", "SELECT pg_advisory_unlock"), ("mysql", "SELECT GET_LOCK", "SELECT RELEASE_LOCK")):
            said.clear()
            server.dialect = dialect
            with self.assertRaises(ZeroDivisionError), Migrator(server)._alone():  # type: ignore[arg-type]
                said.append("work")
                raise ZeroDivisionError
            self.assertEqual(said, [lock, "work", unlock])
            # Giving it back fails: the migration's own error is the one that is told
            server.breaks = True
            with self.assertLogs("lyn.db", "WARNING"), self.assertRaises(ZeroDivisionError), Migrator(server)._alone():  # type: ignore[arg-type]
                raise ZeroDivisionError
            server.breaks = False
        answer["got"] = 0
        for server.dialect in ("postgres", "mysql"):
            said.clear()
            with patch.object(Migrator, "LOCK_WAIT", 0.25), self.assertRaisesRegex(Db.Error, "still running"), Migrator(server)._alone():  # type: ignore[arg-type]
                self.fail("ran without the lock")
            self.assertGreater(len(said), 1 if server.dialect == "postgres" else 0)  # (MySQL waits by itself)

    def test_one_that_fails_leaves_nothing(self) -> None:
        Db.connect(":memory:")
        st = self.studio(files={**self.FILES, "database/migrations/003_bad.sql": "CREATE TABLE bad (id INTEGER); SELECT * FROM nope;"})
        self.assertEqual(st.post("migrations/run"), (500, {"error": "Migration 003_bad: no such table: nope"}))
        self.assertEqual(sorted(Db.connection().tables()), ["_lyn_migrations", "more", "notes"])
        self.assertEqual([m["status"] for m in st.get("migrations")["migrations"]], ["ran", "ran", "pending"])

    def test_the_error_of_a_migration_names_it_and_stays_what_it_was(self) -> None:
        db = Db.connect(":memory:")

        class Teapot(Exception):
            status = 418

        def raises(exc: Exception) -> Any:
            def up(schema: Any, conn: Any) -> None:
                raise exc

            return up

        for exc, told in ((Teapot("short"), "Migration 001: short"), (KeyError("x"), "'Migration 001: x'"), (sqlite3.IntegrityError(1062, "twice"), "(1062, 'Migration 001: twice')"), (Teapot(), "")):
            with self.subTest(told), self.assertRaises(type(exc)) as caught:
                Migrator(db).run([("001", raises(exc))])
            self.assertEqual((str(caught.exception), getattr(caught.exception, "status", None)), (told, getattr(exc, "status", None)))

    def test_no_down_part_and_an_older_table(self) -> None:
        db = Db.connect(":memory:")
        db.execute("CREATE TABLE _lyn_migrations (name VARCHAR(255) PRIMARY KEY, applied_at TEXT NOT NULL)")
        db.execute("INSERT INTO _lyn_migrations VALUES ('000_gone', '2026-01-01')")
        st = self.studio(files={"database/migrations/001_x.sql": "CREATE TABLE x (id INTEGER)"})
        self.assertEqual([(m["migration"], m["status"], m["batch"]) for m in st.get("migrations")["migrations"]], [("001_x", "pending", None), ("000_gone", "ran", 1)])
        self.assertEqual(st.post("migrations/run")[1]["applied"], ["001_x"])
        status, out = st.post("migrations/rollback")
        self.assertEqual((status, "no down part" in out["error"]), (500, True))


class ProfilerTest(StudioCase):
    PAGE = (
        "from lyn import Db\n\n\ndef sign_in(name: str, password: str):\n    Db.table('users').where('api_token', password).first()\n    return True\n\n\n"
        "def Index():\n    ok = state(False)\n\n    def go(e):\n        ok = sign_in('ann', 'pw')\n\n    return <button onClick={go}>{ok}</button>\n"
    )

    def entry(self, method: str = "GET", path: str = "/", body: Any = None, **headers: str) -> dict[str, Any]:
        call(self.site, method, path, {k.replace("_", "-"): v for k, v in headers.items()}, body)
        return Studio(self.site).get("profiler")["entries"][0]

    def setUp(self) -> None:
        super().setUp()
        self.users(("Root", "admin"))
        self.site = self.app(files={"ui/pages/index.lynpy": self.PAGE, "ui/api/x.lynpy": (
            'from lyn import route\n\n\n@route("/reset/{token}")\ndef reset(token: str):\n    raise ValueError(f"no reset for {token}")\n\n\n'
            '@route("/api/save", method="POST")\ndef save(request):\n    return {"password": "hunter2", "ok": True}\n')})  # fmt: skip

    def test_secrets_in_the_address(self) -> None:
        for path in ("/?token=hunter2-secret&page=2", "/?api%5Fkey=hunter2-secret&page=2", "/reset/hunter2-secret?page=2"):
            with self.subTest(path):
                e = self.entry(path=path, referer="http://localhost:8080/login?token=hunter2-secret", x_auth_token="hunter2-secret")
                self.assertNotIn("hunter2-secret", json.dumps(e))
                self.assertIn("page=2", e["uri"])
        self.assertEqual((e["path"], e["route"]["params"], e["route"]["pattern"]), ("/reset/••••••••", {"token": "••••••••"}, "/reset/{token}"))
        self.assertEqual(self.entry(path="/?flag&x=1&token")["uri"], "/?flag&x=1&token")

    def test_secrets_in_positional_arguments(self) -> None:
        rpc = {"x_lyn_rpc": "1", "origin": "http://localhost:8080"}
        e = self.entry("POST", "/_lyn/rpc", {"fn": "sign_in", "args": ["ann", "hunter2-secret"]}, **rpc)
        self.assertEqual((e["status"], e["params"]["body"]["args"]), (200, ["ann", "••••••••"]))
        self.assertEqual(e["queries"][0]["bindings"], ["••••••••"])
        self.assertNotIn("hunter2", json.dumps(e))
        # Of a function that isn't known nothing can be told: all of it is hidden
        e = self.entry("POST", "/_lyn/rpc", {"fn": "sing_in", "args": ["ann", "hunter2-secret", 1234, {"a": ["hunter2-secret"]}, None]}, **rpc)
        self.assertEqual(e["params"]["body"]["args"], ["••••••••"] * 4 + [None])
        e = self.entry("POST", "/_lyn/rpc", {"batch": [{"fn": "sign_in", "args": ["ann", "hunter2-secret"]}, 5]}, **rpc)
        self.assertNotIn("hunter2", json.dumps(e))
        e = self.entry("POST", "/_lyn/rpc", {"fn": ["x"], "args": {"password": "hunter2-secret"}}, **rpc)
        self.assertNotIn("hunter2", json.dumps(e))
        # By name (a call may pass its arguments as an object)
        e = self.entry("POST", "/_lyn/rpc", {"fn": "sign_in", "args": {"name": "ann", "password": "hunter2-secret"}}, **rpc)
        self.assertEqual((e["status"], e["params"]["rpc"]["args"]), (200, {"name": "ann", "password": "••••••••"}))
        self.assertNotIn("hunter2", json.dumps(e))

    def test_secrets_in_bodies_of_every_kind(self) -> None:
        for body, ctype, shown in (
            (b'{"password": "hunter2-secret", "a": 1}', "application/json", {"password": "••••••••", "a": 1}),
            (b'{"password": "hunter2-secret", "a": ', "application/json", "(malformed JSON body, 36 bytes)"),
            (b'"hunter2-secret"', "application/json", "(application/json body, 16 bytes)"),
            (b"[" * 100_000, "application/json", "(malformed JSON body, 100000 bytes)"),
            (b"hunter2-secret", "text/plain; charset=utf-8", "(text/plain body, 14 bytes)"),
            (b"hunter2-secret", "", "(untyped body, 14 bytes)"),
            (b"<password>hunter2-secret</password>", "application/xml", "(application/xml body, 35 bytes)"),
            (b"password=hunter2-secret&a=1", "application/x-www-form-urlencoded", {"password": "••••••••", "a": "1"}),
            (b'--b\r\nContent-Disposition: form-data; name="password"\r\n\r\nhunter2-secret\r\n--b--', "multipart/form-data; boundary=b", None),
            (json.dumps({"card": {"cardNumber": "hunter2-secret", "x": ["y"]}, "x": {"otp_codes": ["hunter2-secret", {"n": "hunter2-secret"}]}}).encode(), "application/json", None),
        ):  # fmt: skip
            with self.subTest(body[:30]):
                e = self.entry("POST", "/api/save", body, content_type=ctype)
                self.assertNotIn("hunter2", json.dumps(e))
                if shown is not None:
                    self.assertEqual(e["params"]["body"], shown)

    def test_what_an_answer_shows(self) -> None:
        e = self.entry("POST", "/api/save", {"a": 1})
        self.assertEqual(e["response"]["preview"], {"password": "••••••••", "ok": True})
        self.entry()
        page = self.entry(cookie=f"{Auth.session_cookie_name()}={Auth.encode_session({'id': 1, '_ref': 1})}")
        self.assertEqual(page["context"]["user"]["email"], "root@x.io")
        self.assertNotRegex(json.dumps(page), r'csrf-token\\" content=\\"[A-Za-z0-9]')
        self.assertEqual((page["method"], page["status"], page["context"]["isImpersonating"], page["route"]["handler"]), ("GET", 200, False, "Index"))
        self.assertEqual((page["queryCount"], page["queries"][1]["rows"]), (len(page["queries"]), 1))
        for key in ("timestamp", "durationMs", "totalSqlMs"):
            self.assertIsInstance(page[key], (int, float))
        # Studio's own look at who is signed in isn't one of the request's queries
        self.assertEqual(self.entry(path="/reset/abcdef-1")["status"], 500)
        e = self.entry(path="/_lyn/none.js", cookie=f"{Auth.session_cookie_name()}={Auth.encode_session({'id': 1, '_ref': 1})}")
        self.assertEqual((e["status"], e["context"]["user"]["name"], e["queryCount"]), (404, "Root", 0))
        from lyn.studio import RequestProfiler

        for broken in (b'{"password": "hunter2', b'{"a":' * 100_000):
            self.assertEqual(RequestProfiler._preview(broken, "application/json", set()), f"(malformed JSON, {len(broken)} bytes)")
        self.assertEqual(RequestProfiler._preview("é".encode() * 600, "text/plain", set()), "é" * 512 + "…")
        self.assertIsNone(RequestProfiler._preview(b"", "text/plain", set()))

    def recorded(self, *, body: bytes = b"", ctype: str = "application/json", res: Any = None, headers: dict[str, str] | None = None, error: str | None = None, queries: Any = None, path: str = "/save") -> dict[str, Any]:
        from lyn.studio import RequestProfiler

        profiler = RequestProfiler()
        req = Request.build(method="POST", path=path, headers={"content-type": ctype, **(headers or {})}, body=body)
        profiler.record_request(req, res, 1.0, queries=queries, error=error)
        return profiler.entries()[0]

    def test_no_form_of_a_secret_is_kept(self) -> None:
        """Whatever the request sent as a password is taken out of the answer, the statements and the error, as each writes it."""
        import html
        from urllib.parse import quote, quote_plus

        secret = 'hunter2-Zoë "x"'
        forms = (secret, quote(secret, safe=""), quote_plus(secret), json.dumps(secret)[1:-1], html.escape(secret), json.dumps(secret, ensure_ascii=False)[1:-1])
        for form in forms:
            for kind in ("text/plain", "text/html", ""):
                with self.subTest(form, kind=kind):
                    e = self.recorded(body=json.dumps({"password": secret}).encode(), res=Response(form + " and more", status=200, headers={"content-type": kind}), error=f"ValueError: no {form}",
                                      headers={"x-note": form}, queries=[{"sql": f"SELECT 1 /* {form} */", "bindings": [], "durationMs": 1.0}])  # fmt: skip
                    self.assertNotIn("hunter2", json.dumps(e, ensure_ascii=False))
                    self.assertEqual((e["error"], e["queries"][0]["sql"]), ("ValueError: no ••••••••", "SELECT 1 /* •••••••• */"))
                    self.assertEqual(e["response"]["preview"], "•••••••• and more")

    def test_numbers_sent_as_secrets(self) -> None:
        e = self.recorded(body=b'{"otp": 123456, "pin_token": 12, "page": 7}', res=Response.json({"code": 123456, "page": 7, "n": 12}), queries=[{"sql": "SELECT 1 WHERE n = ? AND m = ?", "bindings": [123456, 7], "durationMs": 0}])
        self.assertNotIn("123456", json.dumps(e))
        self.assertEqual((e["params"]["body"]["page"], e["response"]["preview"], e["queries"][0]["bindings"]), (7, {"code": "••••••••", "page": 7, "n": 12}, ["••••••••", 7]))

    def test_answers_that_say_secrets_of_their_own(self) -> None:
        secret = "hunter2 &amp; x"
        jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2lnbmF0dXJl"
        for text, kind, wanted in (
            ('{"token": "hunter2", "ok": true}', "text/plain", {"token": "••••••••", "ok": True}),
            (f'[{{"note": "see {jwt}"}}]', "application/json", [{"note": "see ••••••••"}]),
            ('{"token": "hunter2", "ok": tr', "text/plain", '{"token": ••••••••, "ok": tr'), ('{"a": 1, "tokens": ["one", "hunter2"', "text/plain", '{"a": 1, "tokens": [••••••••'), ('{"fn": "x", "args": ["me", "hunter2"', "", '{"fn": "x", "args": [••••••••'),
            (f'<input type="hidden" name="csrf_token" value="{secret}"><meta name="api-key" content="{secret}"><b>Hi</b>', "text/html", '<input type="hidden" name="csrf_token" value="••••••••"><meta name="api-key" content="••••••••"><b>Hi</b>'),
            (f'<input value="{secret}" type="hidden" name="_token"><input value="Ann" name="user">', "text/html", '<input value="••••••••" type="hidden" name="_token"><input value="Ann" name="user">'),
            (f'<input name="user" value="Ann"><p title="{jwt}">', "text/html", '<input name="user" value="Ann"><p title="••••••••">'), ("email=a&api_key=hunter2&page=2", "text/plain", "email=a&api_key=••••••••&page=2"),
            (f"key: {jwt} done", "", "key: •••••••• done"), ("x $2y$10$abcdefghijklmnopqrstuv y", "", "x •••••••• y"), (Auth.hash_password("x", iterations=1000), "text/plain", "••••••••"), ("redis://app:hunter2@h/", "text/plain", "redis://••••••••@h/"),
            ('<a href="/x?token=hunter2&amp;page=2">x</a>', "text/html", '<a href="/x?token=••••••••&amp;page=2">x</a>'), ("1 + 1 = 2, a = b ☕", "text/plain", "1 + 1 = 2, a = b ☕"),
            ('{"className": "Card", "n": 1.5}', "application/json", {"className": "Card", "n": 1.5}),
        ):  # fmt: skip
            with self.subTest(text[:60], kind=kind):
                e = self.recorded(res=Response(text, status=200, headers={"content-type": kind}))
                self.assertEqual(e["response"]["preview"], wanted)
        # A field that is cut off by the profiler itself
        e = self.recorded(res=Response("." * 480 + '<input type="hidden" name="csrf_token" value="hunter2-and-more">', status=200, headers={"content-type": "text/html"}))
        self.assertNotIn("hunter", e["response"]["preview"])
        e = self.recorded(res=Response("." * 470 + '<input value="hunter2-and-more-of-it" type="hidden" name="csrf_token">', status=200, headers={"content-type": "text/html"}))
        self.assertNotIn("hunter", e["response"]["preview"])

    def test_addresses_in_headers(self) -> None:
        e = self.recorded(path="/reset?token=hunter2&page=2#x", headers={"referer": "http://localhost/reset?token=hunter2&page=2", "accept": "text/html;q=0.9"},
                          res=Response("", status=302, headers={"location": "/next?page=2#access_token=hunter2&state=1", "link": "</a?api_key=hunter2>; rel=next"}))  # fmt: skip
        self.assertNotIn("hunter2", json.dumps(e))
        self.assertEqual((e["headers"]["referer"], e["headers"]["accept"]), ("http://localhost/reset?token=••••••••&page=2", "text/html;q=0.9"))
        self.assertEqual((e["response"]["headers"]["location"], e["response"]["headers"]["link"]), ("/next?page=2#access_token=••••••••&state=1", "</a?api_key=••••••••>; rel=next"))

    def test_long_statements_and_errors(self) -> None:
        note = "… (cut at 100,000 characters)"
        secret = "hunter2-Zoë"
        for sql, kept in (("é" + "x" * 99_999,) * 2, ("é" + "x" * 100_000, "é" + "x" * 99_999 + note), ("😀" * 120_000, "😀" * 100_000 + note), ("x" * 99_990 + secret + " y" * 9, "x" * 99_990 + "••••••••" + " y" + note)):
            with self.subTest(len(sql)):
                e = self.recorded(body=json.dumps({"password": secret}).encode(), queries=[{"sql": sql, "bindings": [], "durationMs": 0}])
                self.assertTrue(e["queries"][0]["sql"] == kept)
        e = self.recorded(error="x" * 5000, queries=[{"sql": "SELECT 'redis://app:hunter2@h/', password = 'hunter2'", "bindings": [], "durationMs": 0}])
        self.assertEqual((e["error"], e["queries"][0]["sql"]), ("x" * 1000 + "…", "SELECT 'redis://••••••••@h/', password = ••••••••"))

    def test_a_request_with_many_and_long_queries(self) -> None:
        """The profile holds the first 50 and the start of long values; it says how many there were."""
        from lyn.db import record_queries, recorded_queries, stop_recording

        Db.connect(":memory:").execute("CREATE TABLE f (a, b)")
        token = record_queries()
        try:
            for n in range(60):
                Db.connection().execute("INSERT INTO f (a, b) VALUES (?, ?)", ["x" * 1_000_000, b"y" * 1_000_000])
            Db.connection().query("SELECT '" + "z" * 300_000 + "'")
            found = recorded_queries()
        finally:
            stop_recording(token)
        self.assertEqual((len(found), found.total, [len(v) for v in found[0]["bindings"]], found[0]["bindings"][1]), (50, 61, [2000, 15], "(1000000 bytes)"))
        self.assertGreater(found.total_ms, sum(q["durationMs"] for q in found))
        e = self.recorded(queries=found)
        self.assertEqual((e["queryCount"], len(e["queries"]), e["totalSqlMs"], e["queries"][0]["bindings"][1]), (61, 50, round(found.total_ms, 2), "(1000000 bytes)"))
        # A long secret is known by its start
        long = "s" * 3000
        token = record_queries()
        try:
            Db.connection().query("SELECT ?", [long])
            Db.connection().query(f"SELECT 1 /* {long * 100} */")
            found = recorded_queries()
        finally:
            stop_recording(token)
        self.assertEqual(len(found[1]["sql"]), 200_000)
        self.assertEqual(self.recorded(body=json.dumps({"password": long}).encode(), queries=found[:1])["queries"][0]["bindings"], ["••••••••"])

    def test_clearing_and_its_limit(self) -> None:
        st = Studio(self.site)
        for n in range(85):
            call(self.site, "GET", f"/nope/{n}")
        self.assertEqual(len(st.get("profiler")["entries"]), 80)
        self.assertEqual(st.post("profiler/clear"), (200, {"ok": True}))
        self.assertEqual(st.get("profiler")["entries"], [])


class RoutesTest(StudioCase):
    def test_an_app_without_pages(self) -> None:
        os.makedirs(os.path.join(self.root, "ui"))
        self.write("lyn.json", '{"pages": false}')
        from lyn import Config, Project

        st = Studio(App(Project(Config.load_file(self.root))).hot())
        self.assertEqual(st.get("routes"), {"pages": [], "endpoints": [], "serverFunctions": []})
        self.assertEqual(st.get("diagnostics"), {"files": 0, "checked": [], "problems": []})
        self.assertEqual((st.get("overview")["pagesCount"], st.get("ui/catalog")["files"]), (0, []))
        Db.connect(":memory:")
        self.assertIn("no pages folder", st.post("ui/crud", {"model": "Task", "fields": "title"})[1]["error"])

    def test_guards_and_services_are_shown_as_written(self) -> None:
        st = self.studio(files={"ui/api/x.lynpy": (
            'from lyn import auth, rate_limit, route\n\n\n@auth("admin")\n@rate_limit(max=5, per=60)\n@route("/api/x/{id}", methods=["GET", "POST"])\ndef x(id: int, q: str = ""):\n    return id\n')})  # fmt: skip
        rows = st.get("routes")["endpoints"]
        self.assertEqual([(r["method"], r["path"], r["params"], r["attributes"]) for r in rows],
                         [(m, "/api/x/{id}", [{"name": "id", "type": "int", "optional": False}, {"name": "q", "type": "str", "optional": True}], ["@auth('admin')", "@rate_limit(max=5, per=60)"]) for m in ("GET", "POST")])  # fmt: skip
        self.assertEqual((rows[0]["file"], rows[0]["line"]), ("ui/api/x.lynpy", 7))
        matrix = st.get("middlewares")["routes"]
        self.assertEqual([(m["target"], m["protected"]) for m in matrix], [("/", False), ("/api/x/{id}", True)])
        self.addCleanup(Service.reset)
        Service.register("billing", "http://127.0.0.1:9001", secret=SECRET)
        out = st.get("services")
        self.assertEqual([(s["name"], s["url"], s["replicas"], s["signed"]) for s in out["services"]], [("billing", "http://127.0.0.1:9001", 1, True)])
        self.assertNotIn(SECRET, json.dumps(out))

    def test_a_file_that_does_not_compile(self) -> None:
        st = self.studio()
        self.write("ui/pages/bad.lynpy", "def Bad(:\n")
        out = st.get("diagnostics")
        self.assertEqual([(p["file"], p["line"]) for p in out["problems"]], [("ui/pages/bad.lynpy", 1)])
        self.assertEqual(st.ask("GET", "overview").status, 200)


class ProductionTest(StudioCase):
    def test_everything_is_off(self) -> None:
        for key in ("APP_ENV", "LYN_ENV"):
            os.environ[key] = "production"
            app = self.app({"studio": True, "debug": True})
            for method, path in (("GET", "/_lyn/studio"), ("GET", "/_lyn/studio/api/overview"), ("POST", "/_lyn/studio/api/db/query"), ("GET", "/_lyn/studio/api/ui/remote/demo?file=a&demo=b"),
                                 ("GET", "/_lyn/admin"), ("POST", "/_lyn/admin/api/dev-login"), ("GET", "/_lyn/hmr")):  # fmt: skip
                with self.subTest(f"{key} {method} {path}"):
                    res = call(app, method, path, {**Studio.HEADERS, "x-lyn-admin": "1"}, {"sql": "SELECT 1"} if method == "POST" else None)
                    self.assertIn(res.status, (404, 405))
                    self.assertNotIn("Studio", res.body_string)
            app.studio(guard=lambda r: True)
            self.assertEqual(call(app, "GET", "/_lyn/studio").status, 404)
            del os.environ[key]


class PeersTest(StudioCase):
    def test_no_proxy_in_between(self) -> None:
        app = self.app()
        self.assertEqual(call(app, "GET", "/_lyn/studio").status, 200)
        for name in ("x-forwarded-for", "x-forwarded-proto", "x-forwarded-port", "cf-connecting-ip", "cf-ray", "via", "forwarded", "x-real-ip"):
            with self.subTest(name):
                self.assertEqual(call(app, "GET", "/_lyn/studio", {name: "1"}).status, 404)
                self.assertEqual(call(app, "GET", "/_lyn/studio/api/overview", {**Studio.HEADERS, name: "1"}).status, 404)
        os.environ["LYN_STUDIO_HOSTS"] = "quick-fox.trycloudflare.com"
        res = call(app, "GET", "/_lyn/studio", {"host": "quick-fox.trycloudflare.com", "x-forwarded-for": "203.0.113.7"})
        self.assertEqual(res.status, 404)

    def test_the_page_needs_get(self) -> None:
        app = self.app()
        self.assertEqual(call(app, "POST", "/_lyn/studio").status, 405)
        self.assertEqual(call(app, "HEAD", "/_lyn/studio").body_string, "")
        self.assertEqual(call(app, "GET", "/_lyn/studio/other").status, 404)
        self.assertEqual(call(app, "GET", "/_lyn/studio/api/nope", Studio.HEADERS).status, 404)
        self.assertEqual(call(app, "GET", "/_lyn/studio/api/nope").status, 403)
