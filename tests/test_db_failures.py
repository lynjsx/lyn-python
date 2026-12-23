"""What a statement, a transaction or a connection leaves behind when it fails."""

from __future__ import annotations

import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from typing import Any
from unittest.mock import patch

from devtools_base import together

from lyn import Db
from lyn.migrations import Migrator
from lyn.sql_guard import select

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class Case(unittest.TestCase):
    def setUp(self) -> None:
        Db.reset()
        self.addCleanup(Db.reset)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.path = os.path.join(tmp.name, "app.sqlite3")

    def other(self, sql: str, *params: Any) -> list[Any]:
        """What another program sees in the file: only what is committed."""
        conn = sqlite3.connect(self.path, timeout=0.2)
        try:
            with conn:
                return conn.execute(sql, params).fetchall()
        finally:
            conn.close()


class RefusedStatementTest(Case):
    def setUp(self) -> None:
        super().setUp()
        self.conn = Db.connect(self.path, foreign_keys=True)
        self.conn.execute("CREATE TABLE people (id INTEGER PRIMARY KEY, email TEXT NOT NULL UNIQUE)")
        self.conn.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, person INTEGER REFERENCES people (id))")
        self.conn.table("people").insert({"email": "a@x.example"})

    def test_what_is_written_after_a_refused_statement_is_kept(self) -> None:
        refused = {
            "unique": ("INSERT INTO people (email) VALUES (?)", ["a@x.example"]),
            "not null": ("INSERT INTO people (email) VALUES (?)", [None]),
            "foreign key": ("INSERT INTO notes (person) VALUES (?)", [99]),
            "a value that can't be bound": ("INSERT INTO people (email) VALUES (?)", [object()]),
            "a missing table": ("INSERT INTO nowhere (email) VALUES (?)", ["b"]),
        }
        for number, (why, (sql, params)) in enumerate(refused.items()):
            for run in (self.conn.execute, self.conn.query):
                with self.subTest(why, by=run.__name__):
                    with self.assertRaises(sqlite3.Error):
                        run(sql, params)
                    self.assertFalse(Db.in_transaction())
                    mail = f"{run.__name__}-{number}@x.example"
                    self.conn.table("people").insert({"email": mail})
                    self.assertEqual(self.other("SELECT count(*) FROM people WHERE email = ?", mail), [(1,)])

    def test_a_locked_database_is_the_same(self) -> None:
        self.conn._ensure_sqlite().execute("PRAGMA busy_timeout = 10")
        blocker = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(blocker.close)
        blocker.execute("BEGIN IMMEDIATE")
        with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
            self.conn.table("people").insert({"email": "b@x.example"})
        blocker.execute("ROLLBACK")
        self.assertFalse(Db.in_transaction())
        self.conn.table("people").insert({"email": "c@x.example"})
        self.assertEqual(self.other("SELECT email FROM people WHERE id > 1"), [("c@x.example",)])

    def test_query_commits_what_it_wrote(self) -> None:
        rows = self.conn.query("INSERT INTO people (email) VALUES (?) RETURNING id, email", ["r@x.example"])
        self.assertEqual(rows, [{"id": 2, "email": "r@x.example"}])
        self.assertEqual(self.other("SELECT id FROM people WHERE email = 'r@x.example'"), [(2,)])

    def test_inside_a_transaction_the_block_decides(self) -> None:
        with self.conn.transaction():
            self.conn.table("people").insert({"email": "kept@x.example"})
            with self.assertRaises(sqlite3.IntegrityError):
                self.conn.table("people").insert({"email": "a@x.example"})
            self.assertTrue(Db.in_transaction())
        self.conn.execute("BEGIN")
        self.conn.table("people").insert({"email": "raw@x.example"})
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.table("people").insert({"email": "a@x.example"})
        self.conn.execute("COMMIT")
        self.assertEqual(self.other("SELECT count(*) FROM people"), [(3,)])

    def test_the_first_error_is_the_one_that_is_told(self) -> None:
        class Gone:
            """A driver whose connection breaks: every rollback fails."""

            in_transaction = False

            def cursor(self) -> Any:
                raise sqlite3.IntegrityError("the first error")

            def rollback(self) -> None:
                raise ConnectionError("the server is gone")

        conn = Db.connect(native=Gone(), dialect="postgres", name="gone")
        with self.assertLogs("lyn.db", "WARNING") as logged, self.assertRaisesRegex(sqlite3.IntegrityError, "the first error"):
            conn.execute("INSERT INTO t VALUES (1)")
        self.assertIn("the server is gone", logged.output[0])

    def test_a_rollback_that_fails_doesn_t_replace_the_block_s_error(self) -> None:
        real = self.conn._ensure_sqlite()

        class Driver:
            def __init__(self, fails: str) -> None:
                self.fails = fails

            def execute(self, sql: str, *params: Any) -> Any:
                if sql.startswith(self.fails):
                    raise sqlite3.OperationalError("the disk is gone")
                return real.execute(sql, *params)

            def __getattr__(self, name: str) -> Any:
                return getattr(real, name)

        for nested, fails in ((False, "ROLLBACK"), (True, "ROLLBACK TO")):
            with self.subTest(nested=nested):
                self.conn._conn = Driver(fails)  # type: ignore[assignment]
                try:
                    with self.assertLogs("lyn.db", "WARNING"), self.assertRaisesRegex(KeyError, "mine"):
                        with self.conn.transaction():
                            if not nested:
                                raise KeyError("mine")
                            with self.conn.transaction():
                                raise KeyError("mine")
                finally:
                    self.conn._conn = real
                    if real.in_transaction:
                        real.rollback()
                self.assertEqual(self.conn.transaction_level(), 0)


class OtherDriverTest(Case):
    def test_a_missing_table_isn_t_a_database_that_is_away(self) -> None:
        """With a driver that Lyn doesn't know, which can't be asked for its list of tables."""
        real = sqlite3.connect(":memory:")
        self.addCleanup(real.close)
        real.execute("CREATE TABLE users (id INTEGER)")

        class Driver:
            refused = ""

            def cursor(self) -> Any:
                return self

            description = (("id",),)

            def execute(self, sql: str) -> None:
                if re.fullmatch(self.refused, sql):
                    raise ConnectionError("the server is gone")
                real.execute(sql.replace(" FROM dual", ""))

            def fetchall(self) -> list[Any]:
                return []

        driver = Driver()
        conn = Db.connect(native=driver, name="other")
        self.assertEqual((conn.has_table("users"), conn.columns("users")), (True, [{"name": "id", "type": ""}]))
        for driver.refused in ("", "SELECT 1", "SELECT 1 FROM dual"):  # (Oracle has no SELECT without FROM)
            self.assertEqual((conn.has_table("nothing"), conn.columns("nothing")), (False, []))
        driver.refused = ".*"
        for ask in (conn.has_table, conn.columns):
            with self.assertRaisesRegex(ConnectionError, "gone"):
                ask("users")


class OpeningTest(Case):
    def test_everybody_gets_the_one_connection(self) -> None:
        made: list[Any] = []

        def slow() -> Any:
            time.sleep(0.05)
            conn = Db.Connection(path=self.path)
            made.append(conn)
            return conn

        for name in ("default", "reports"):
            Db.register(slow, name=name)
        self.assertEqual(len({id(c) for c in together(*[Db.connection] * 8)}), 1)

        def reports() -> Any:
            with Db.as_default("reports"):
                return Db.connection()

        self.assertEqual(len({id(c) for c in together(*[reports] * 8)}), 1)
        self.assertEqual(len(made), 2)
        # Registered again, it is a new one
        Db.register(slow)
        self.assertIsNot(Db.connection(), made[0])

    def test_a_factory_may_use_another_connection(self) -> None:
        Db.connect(self.path, name="settings").execute("CREATE TABLE s (path TEXT)")
        Db.table("s", connection="settings").insert({"path": ":memory:"})
        Db.register(lambda: Db.Connection(path=Db.table("s", connection="settings").value("path")))
        self.assertEqual(Db.connection().query("SELECT 1 AS n"), [{"n": 1}])

    def test_a_file_that_is_locked_when_it_is_opened(self) -> None:
        self.other("CREATE TABLE people (id INTEGER PRIMARY KEY)")
        self.other("CREATE TABLE notes (person INTEGER REFERENCES people (id))")
        blocker = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
        self.addCleanup(blocker.close)
        blocker.execute("BEGIN EXCLUSIVE")
        free = threading.Timer(0.3, blocker.execute, ["ROLLBACK"])
        free.start()
        self.addCleanup(free.join)
        conn = Db.connect(self.path, wal=True, foreign_keys=True)
        with self.assertRaises(sqlite3.IntegrityError):  # the references are checked, however late WAL came
            conn.table("notes").insert({"person": 1})
        self.assertEqual(conn.query("PRAGMA journal_mode"), [{"journal_mode": "wal"}])

    def test_one_that_stays_locked_is_used_without_wal(self) -> None:
        self.other("CREATE TABLE people (id INTEGER PRIMARY KEY)")
        blocker = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(blocker.close)
        blocker.execute("BEGIN IMMEDIATE")
        conn = Db.connect(self.path, wal=True, foreign_keys=True)
        with patch.object(Db.Connection, "WAL_WAIT", 0.05), self.assertLogs("lyn.db", "WARNING"):
            self.assertEqual(conn.query("PRAGMA foreign_keys"), [{"foreign_keys": 1}])

    def test_several_programs_open_a_new_file_at_once(self) -> None:
        code = (
            "import sys\nfrom lyn import Db\nc = Db.connect(sys.argv[1], wal=True, foreign_keys=True)\n"
            "print(c.query('PRAGMA foreign_keys')[0]['foreign_keys'], c.query('PRAGMA journal_mode')[0]['journal_mode'])\n"
        )
        env = {**os.environ, "PYTHONPATH": REPO, "PYTHONDONTWRITEBYTECODE": "1"}
        run = [subprocess.Popen([sys.executable, "-c", code, self.path], stdout=subprocess.PIPE, text=True, env=env) for _ in range(6)]
        self.assertEqual([p.communicate(timeout=60)[0].strip() for p in run], ["1 wal"] * 6)

    def test_a_connection_that_can_t_be_opened_isn_t_kept_half_open(self) -> None:
        with open(self.path, "wb") as fh:
            fh.write(b"this is not a database, but long enough to be looked at " * 10)
        conn = Db.connect(self.path, wal=True)
        for _ in range(2):
            with self.assertRaises(sqlite3.DatabaseError):
                conn.query("SELECT 1 FROM sqlite_master")
            self.assertIsNone(conn._conn)
        with self.assertRaises(sqlite3.DatabaseError):
            Db.has_table("people")  # (not: it has no such table)


if __name__ == "__main__":
    unittest.main()
