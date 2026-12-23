"""Studio, the CRUD generator, migrations and the queue on PostgreSQL and MySQL/MariaDB, when the environment names one
(see test_align_database.py). Each test makes its tables anew in that database."""

from __future__ import annotations

import os
import unittest
from typing import Any
from unittest.mock import patch

from devtools_base import call, together
from test_align_database import _options
from test_devtools_studio import StudioCase
from lyn import Db, Permissions, Queue
from lyn.db import Connection
from lyn.migrations import Migrator
from lyn.table_reader import quote

ODD = ("order-items", "two words", 'he said "hi"', "it's", "größe", "日本", "a;b", "100%", "</script>", "select", "?")


class ServerCases(StudioCase):
    bytes_type = "BYTEA"

    def connect(self) -> Any:
        raise NotImplementedError

    def setUp(self) -> None:
        super().setUp()
        self.conn = Db.connect(native=self.another().native)
        self.drop_all()
        self.addCleanup(self.drop_all)

    def another(self) -> Connection:
        native = self.connect()
        self.addCleanup(native.close)
        return Connection(native=native)

    def drop_all(self) -> None:
        for name in Db.connection().tables():
            Db.connection().execute(f"DROP TABLE {quote(name, self.conn.dialect)}{' CASCADE' if self.conn.dialect == 'postgres' else ''}")

    def test_tables_of_any_name_and_their_values(self) -> None:
        st = self.studio()
        for n, name in enumerate(ODD):
            quoted = quote(name, self.conn.dialect)
            self.conn.execute(f"CREATE TABLE {quoted} ({quoted} VARCHAR(80), n BIGINT, b {self.bytes_type}, d DECIMAL(12, 2), t TIMESTAMP NULL)")
            if n % 2:
                self.conn.native.cursor().execute(f"INSERT INTO {quoted.replace('%', '%%')} VALUES (%s, %s, %s, %s, %s)", (name, 2**53 + 1, b"\xff\x00", "10.50", "2026-12-22 10:00:00"))
                self.conn.native.commit()
        out = st.get("db/tables")
        self.assertEqual((out["driver"], sorted(t["name"] for t in out["tables"])), (self.conn.dialect, sorted(ODD)))
        for n, name in enumerate(ODD):
            with self.subTest(name):
                table = next(t for t in out["tables"] if t["name"] == name)
                self.assertEqual((table["rows"], [c["name"] for c in table["columns"]]), (n % 2, [name, "n", "b", "d", "t"]))
                page = st.get("db/rows?table=" + "".join(f"%{b:02X}" for b in name.encode()))
                self.assertEqual([(r[name], r["n"], r["b"], r["t"][:10]) for r in page["items"]], [(name, str(2**53 + 1), "(2 bytes)", "2026-12-22")] * (n % 2))

    def test_what_is_told_of_a_column(self) -> None:
        self.conn.execute("CREATE TABLE parts (shop INTEGER, n INTEGER, title VARCHAR(20) NOT NULL DEFAULT 'none', PRIMARY KEY (shop, n))")
        self.conn.execute("CREATE TABLE other_parts (shop INTEGER, n INTEGER)")
        found = {t["name"]: t["columns"] for t in self.studio().get("db/tables")["tables"]}
        self.assertEqual([(c["name"], c["nullable"], c["pk"]) for c in found["parts"]], [("shop", False, True), ("n", False, True), ("title", False, False)])
        self.assertIn("none", found["parts"][2]["default"])
        self.assertEqual([(c["nullable"], c["default"], c["pk"]) for c in found["other_parts"]], [(True, None, False)] * 2)

    def test_the_sql_runner_reads_only(self) -> None:
        st = self.studio()
        self.conn.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, body VARCHAR(20))")
        self.conn.execute("INSERT INTO notes VALUES (1, 'a')")
        self.assertEqual(st.post("db/query", {"sql": "SELECT id, body FROM notes"})[1]["rows"], [{"id": 1, "body": "a"}])
        self.assertEqual(st.post("db/query", {"sql": "SELECT nope FROM notes"})[0], 500)
        self.assertEqual(st.post("db/query", {"sql": self.WRITING_READ})[0], self.WRITING_STATUS)
        self.assertEqual(st.post("db/query", {"sql": "INSERT INTO notes VALUES (2, 'b')"})[0], 403)
        self.assertEqual(self.conn.table("notes").count(), 1)
        self.assertEqual(st.post("db/query", {"sql": "INSERT INTO notes VALUES (2, 'b')", "allowWrite": True})[1]["affected"], 1)
        self.conn.execute("INSERT INTO notes VALUES (3, 'c')")  # the app's connection writes as before
        self.assertEqual(self.another().table("notes").count(), 3)

    WRITING_READ, WRITING_STATUS = "SELECT * FROM notes INTO OUTFILE '/tmp/x'", 403

    def test_ids_of_another_type(self) -> None:
        self.conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name VARCHAR(20), email VARCHAR(40), role VARCHAR(20))")
        self.conn.execute("INSERT INTO users VALUES (7, 'Mia', 'mia@x.io', 'member')")
        st = self.studio()
        for wrong in ("abc", "007", "7x", "1 OR 1=1", "", str(2**80), "é"):
            with self.subTest(wrong):
                self.assertIn(st.post("impersonation/start", {"id": wrong})[0], (400, 404))
                self.assertEqual(self.conn.table("users").count(), 1)  # (a failed statement didn't leave the connection unusable)
        self.assertEqual(st.post("impersonation/start", {"id": "7"})[1]["currentUser"]["name"], "Mia")

    def test_migrations_at_the_same_moment(self) -> None:
        folder = self.folder()
        self.write("001_notes.py", "import time\n\n\ndef up(schema, db):\n    time.sleep(0.2)\n    schema.create('notes', lambda t: t.id())\n\n\ndef down(schema, db):\n    schema.drop('notes')\n", folder)
        self.write("002_more.sql", "CREATE TABLE more (id INTEGER);\n-- down\nDROP TABLE more;\n", folder)
        out = together(*[lambda c=self.another(): Migrator(c).run_dir(folder) for _ in range(3)])
        self.assertEqual(sorted(n for o in out for n in o), ["001_notes", "002_more"], out)
        out = together(*[lambda c=self.another(): Migrator(c).rollback(folder) for _ in range(2)])
        self.assertEqual(sorted(n for o in out for n in o), ["001_notes", "002_more"], out)

    def test_a_migrator_doesn_t_wait_for_ever(self) -> None:
        other = Migrator(self.another())
        with Migrator(self.conn)._alone(), patch.object(Migrator, "LOCK_WAIT", 1), self.assertRaisesRegex(Db.Error, "still running"):
            other.run([("001", "CREATE TABLE late (id INTEGER)")])
        self.assertEqual(other.run([("001", "CREATE TABLE late (id INTEGER)")]), ["001"])

    def test_the_sql_runner_waits_for_the_end_of_an_open_transaction(self) -> None:
        st = self.studio()
        self.conn.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY)")
        self.conn.execute("BEGIN")
        self.conn.execute("INSERT INTO notes VALUES (1)")
        status, out = st.post("db/query", {"sql": "SELECT id FROM notes"})
        self.assertEqual((status, "transaction is open" in out["error"]), (500, True), out)
        self.conn.execute("COMMIT")
        self.assertEqual(self.another().table("notes").count(), 1)
        self.assertEqual(st.post("db/query", {"sql": "SELECT id AS n, id + 1 AS n FROM notes"})[1]["rows"], [{"n": 1, "n (2)": 2}])

    def test_a_refused_statement_leaves_nothing_open(self) -> None:
        self.conn.execute("CREATE TABLE people (email VARCHAR(40) NOT NULL UNIQUE)")
        self.conn.table("people").insert({"email": "a"})
        for run in (self.conn.execute, self.conn.query):
            for value in ("a", None):
                with self.assertRaises(Exception):
                    run("INSERT INTO people (email) VALUES (?)", [value])
        self.conn.table("people").insert({"email": "b"})
        self.assertEqual(self.another().table("people").count(), 2)

    def test_a_job_is_tried_again_once(self) -> None:
        Queue.use_database()
        Queue.define("sync", lambda payload, job: 1 / 0, max_attempts=1)
        job = Queue.dispatch("sync")
        Queue.work_next()
        st = self.studio()
        self.assertEqual(st.get("queue")["failed"][0]["exception_class"], "ZeroDivisionError")
        out = together(*[lambda: st.post("queue/retry", {"id": job})] * 3)
        self.assertEqual(sum(o[1].get("retried", 0) for o in out), 1, out)

    def test_a_crud_page_for_a_table_that_is_there(self) -> None:
        self.conn.execute("CREATE TABLE people (id INTEGER PRIMARY KEY, name VARCHAR(20) NOT NULL, age INTEGER, api_token VARCHAR(20))")
        self.conn.execute("INSERT INTO people VALUES (1, 'Ann', 30, 'hidden')")
        st = self.studio()
        status, out = st.post("ui/crud", {"model": "People"})
        self.assertEqual((status, out["table"]), (200, "people"), out)
        page = call(st.app, "GET", "/people").body_string
        self.assertIn("Ann", page)
        self.assertNotIn("hidden", page)
        status, out = st.post("ui/crud", {"model": "Task", "fields": "title:string,done:boolean"})
        self.assertEqual((status, self.conn.has_table("tasks")), (200, True), out)

    def test_roles_are_saved_whole_or_not_at_all(self) -> None:
        self.conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name VARCHAR(20), email VARCHAR(40), role VARCHAR(20))")
        role = Permissions.create_role("Editors", permissions=["posts.edit"])
        with self.assertRaises(ValueError):
            Permissions.create_role("Again", slug=role["slug"], permissions=["posts.edit"])
        self.assertEqual(self.conn.table("lyn_roles").count(), 1)


@unittest.skipUnless(os.environ.get("LYN_TEST_POSTGRES"), "LYN_TEST_POSTGRES isn't set")
class PostgresStudioTest(ServerCases):
    WRITING_READ, WRITING_STATUS = "SELECT add_note()", 500  # (nothing in its words says that it writes)

    def connect(self) -> Any:
        import psycopg

        return psycopg.connect(**_options("LYN_TEST_POSTGRES"))

    def test_the_sql_runner_reads_only(self) -> None:
        self.conn.execute("CREATE OR REPLACE FUNCTION add_note() RETURNS integer LANGUAGE plpgsql AS 'BEGIN INSERT INTO notes VALUES (9, ''x''); RETURN 9; END'")
        super().test_the_sql_runner_reads_only()


@unittest.skipUnless(os.environ.get("LYN_TEST_POSTGRES"), "LYN_TEST_POSTGRES isn't set")
class Psycopg2StudioTest(PostgresStudioTest):
    def connect(self) -> Any:
        try:
            import psycopg2
        except ImportError:
            raise unittest.SkipTest("psycopg2 isn't installed") from None
        native = psycopg2.connect(**_options("LYN_TEST_POSTGRES"))
        native.autocommit = True  # as some apps have it: BEGIN and COMMIT are statements then
        return native


@unittest.skipUnless(os.environ.get("LYN_TEST_MYSQL"), "LYN_TEST_MYSQL isn't set")
class MysqlStudioTest(ServerCases):
    bytes_type = "BLOB"

    def connect(self) -> Any:
        import pymysql

        opts: dict[str, Any] = _options("LYN_TEST_MYSQL")
        return pymysql.connect(**{**opts, "port": int(opts.get("port", 3306)), "charset": "utf8mb4"})


del ServerCases  # (the class with the tests is no test of its own)

if __name__ == "__main__":
    unittest.main()
