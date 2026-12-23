"""Studio and an app with several databases: which there are, reading and writing on the chosen one, and migrations on another
than the default one, which must never touch the default."""

from __future__ import annotations

import json
import os
import threading
import unittest
from typing import Any
from unittest.mock import patch

from devtools_base import DevtoolsCase, Studio, data
from test_devtools_shapes import problem, shapes
from lyn import App, Db, LiveHub, Queue
from lyn.db import Connection, DbError
from lyn.migrations import Migrator

SECRET_ADDRESS = "postgresql://app:S3cr/et@1@db.internal:5432/x"
ACTIONS: tuple[tuple[str, Any], ...] = (("db/tables", None), ("db/rows", None), ("migrations", None), ("db/query", {"sql": "SELECT 1 AS one"}), ("migrations/run", {}), ("migrations/rollback", {}))


class ConnectionsCase(DevtoolsCase):
    def setUp(self) -> None:
        super().setUp()
        self.shapes = shapes()

    def file(self, name: str) -> str:
        return os.path.join(self.root, f"{name}.sqlite")

    def open(self, *names: str) -> None:
        for name in names:
            Db.register(lambda path=self.file(name): Connection(path=path), name=name, dialect="sqlite")

    def with_migrations(self, **files: str) -> Studio:
        return Studio(self.app(files={f"database/migrations/{name}": text for name, text in {k.replace("_dot_", "."): v for k, v in files.items()}.items()}))

    def ask(self, st: Studio, action: str, body: Any = None, connection: Any = ...) -> tuple[int, Any]:
        if body is None:
            from urllib.parse import quote

            query = "" if connection is ... else f"&connection={quote(connection, errors='surrogateescape')}"
            res = st.ask("GET", f"{action}?table=t{query}")
        else:
            res = st.ask("POST", action, {**body, **({} if connection is ... else {"connection": connection})})
        out = data(res)
        if res.status == 200:
            self.assertIsNone(problem(self.shapes[action], out, action, set()))
        return res.status, out

    @staticmethod
    def dump(name: str) -> list[Any]:
        return list(Db.connection(name)._conn.iterdump())


class ListTest(ConnectionsCase):
    def test_which_there_are(self) -> None:
        def none(why: str) -> Any:
            raise AssertionError(f"{why} was opened")

        Db.register(lambda: none("warehouse"), name="warehouse", dialect="postgres")
        self.open("default", "7", "o'brien </script>")
        Db.register(lambda: none(SECRET_ADDRESS), name="unknown")
        Db.connect(":memory:", name="open")
        st = Studio(self.app())
        out = st.get("db/connections")
        self.assertIsNone(problem(self.shapes["db/connections"], out, "db/connections", set()))
        self.assertEqual(out, {"default": "default", "connections": [
            {"name": "default", "driver": "sqlite"}, {"name": "open", "driver": "sqlite"}, {"name": "warehouse", "driver": "postgres"},
            {"name": "7", "driver": "sqlite"}, {"name": "o'brien </script>", "driver": "sqlite"}, {"name": "unknown", "driver": None}]})  # fmt: skip
        self.assertFalse(os.path.exists(self.file("default")), "no database file is made for it")
        # One that is registered again is another one, whose kind isn't known
        self.open("unknown")
        Db.register(lambda: none("7"), name="7")
        self.assertEqual((Db.drivers()["unknown"], Db.drivers()["7"]), ("sqlite", None))
        with self.assertRaises((ValueError, DbError)):
            Db.register(lambda: none("x"), dialect="nosuchdatabase")

    def test_without_any(self) -> None:
        st = Studio(self.app())
        self.assertEqual(st.get("db/connections"), {"default": None, "connections": []})
        for action, body in ACTIONS:
            self.assertEqual(self.ask(st, action, body, "default")[0], 404, action)
        self.assertEqual(self.ask(st, "db/tables"), (200, {"connected": False, "tables": []}))
        self.assertEqual(self.ask(st, "migrations"), (200, {"connected": False, "migrations": []}))
        for action, body in (("db/rows", None), *ACTIONS[3:]):
            self.assertEqual(self.ask(st, action, body, ""), (400, {"error": "Database is not connected"}), action)

    def test_named_ones_and_no_default(self) -> None:
        self.open("shop", "log")
        Db.connection("shop").execute("CREATE TABLE t (id INTEGER)")
        st = self.with_migrations(**{"001_a_dot_sql": "CREATE TABLE made (id INTEGER);\n-- down\nDROP TABLE made;"})
        self.assertEqual((st.get("db/connections")["default"], self.ask(st, "db/tables")[1]["connected"], self.ask(st, "migrations")[1]["connected"]), (None, False, False))
        self.assertEqual(self.ask(st, "db/tables", None, "shop")[1]["tables"][0]["name"], "t")
        self.assertEqual(self.ask(st, "migrations/run", {}, "log")[1]["applied"], ["001_a"])
        self.assertEqual((Db.connection("log").tables(), Db.connection("shop").tables(), Db.has_connection()), (["_lyn_migrations", "made"], ["t"], False))
        self.assertEqual(self.ask(st, "migrations/rollback", {}, "log")[1]["rolledBack"], ["001_a"])


class NamesTest(ConnectionsCase):
    def test_a_name_no_connection_has(self) -> None:
        self.open("default", "7", "Reports")
        st = Studio(self.app())
        for other in ("reports", "REPORTS", " Reports", "Reports ", "Reports\0", "07", "7.0", "sqlite:/etc/passwd", "../default", "</script>", "é" * 5000, "0"):
            for action, body in ACTIONS:
                with self.subTest(action, connection=other[:20]):
                    said = "é" * 100 + "…" if len(other) > 1000 else other
                    self.assertEqual(self.ask(st, action, body, other), (404, {"error": f'No connection is called "{said}"'}))
        self.assertIn("\ufffd", self.ask(st, "db/tables", None, "\udcff")[1]["error"])

    def test_values_that_are_no_name(self) -> None:
        self.open("default", "7")
        st = Studio(self.app())
        for wrong in (True, False, ["7"], {"7": 1}):
            for action, body in ACTIONS[3:]:
                with self.subTest(action, connection=wrong):
                    self.assertEqual(self.ask(st, action, body, wrong), (422, {"error": '"connection" must be text'}))
        for same in (..., None, "", "default"):
            self.assertEqual(self.ask(st, "db/query", ACTIONS[3][1], same)[0], 200)
        self.assertEqual(self.ask(st, "db/query", {"sql": "CREATE TABLE seven (id INTEGER)", "allowWrite": True}, 7)[0], 200)
        self.assertEqual((Db.connection().tables(), Db.connection("7").tables()), ([], ["seven"]))


class ReadingTest(ConnectionsCase):
    def test_tables_and_rows(self) -> None:
        self.open("default", "reports")
        Db.connection().execute("CREATE TABLE here (id INTEGER)")
        there = Db.connection("reports")
        there.execute("CREATE TABLE t (id INTEGER, note TEXT)")
        there.execute("INSERT INTO t VALUES (9007199254740993, 'x'), (2, NULL)")
        st = Studio(self.app())
        asked: list[str] = []
        query = Connection.query

        def noted(conn: Any, sql: str, params: Any = ()) -> Any:
            asked.append(sql)
            return query(conn, sql, params)

        with patch.object(Connection, "query", noted):
            _, out = self.ask(st, "db/tables", None, "reports")
            self.assertEqual([(t["name"], t["rows"], len(t["columns"])) for t in out["tables"]], [("t", None, 2)])
            self.assertNotIn("COUNT", " ".join(asked).upper())  # (it may be a warehouse with billions of rows)
            self.assertEqual([t["rows"] for t in self.ask(st, "db/tables", None, "default")[1]["tables"]], [0])
        _, rows = self.ask(st, "db/rows", None, "reports")
        self.assertEqual((rows["total"], [r["id"] for r in rows["items"]]), (2, ["9007199254740993", 2]))
        self.assertEqual(self.ask(st, "db/rows"), (404, {"error": "Unknown table"}))

    def test_queries(self) -> None:
        self.open("default", "reports")
        Db.connection("reports").execute("CREATE TABLE t (id INTEGER)")
        st = Studio(self.app())
        for more in ({}, {"allowWrite": False}):
            self.assertEqual(self.ask(st, "db/query", {"sql": "INSERT INTO t VALUES (1)", **more}, "reports")[0], 403)
        self.assertEqual(self.ask(st, "db/query", {"sql": "INSERT INTO t VALUES (1)", "allowWrite": True}, "reports")[1]["affected"], 1)
        self.assertEqual(self.ask(st, "db/query", {"sql": "SELECT * FROM t"}, "reports")[1]["rows"], [{"id": 1}])
        self.assertEqual(self.ask(st, "db/query", {"sql": "SELECT * FROM t"})[0], 500)  # the default one has no such table
        for name in ("default", "reports"):
            self.assertEqual(Db.connection(name).query("PRAGMA query_only"), [{"query_only": 0}])

    def test_reading_changes_no_schema(self) -> None:
        self.open("default", "reports")
        LiveHub.use_database()
        Queue.use_database()
        st = self.with_migrations(**{"001_a_dot_sql": "CREATE TABLE made (id INTEGER);"})
        before = [Db.connection(name).query("SELECT * FROM sqlite_master") for name in ("default", "reports")]
        for action in ("overview", "live", "schedules", "mail", "db/connections", "queue", "impersonation", "cache", "diagnostics", "profiler", "graph"):
            self.assertEqual(st.ask("GET", action).status, 200, action)
        for name in ("default", "reports"):
            for action in ("db/tables", "migrations"):
                self.assertEqual(self.ask(st, action, None, name)[0], 200)
        self.assertEqual([Db.connection(name).query("SELECT * FROM sqlite_master") for name in ("default", "reports")], before)
        self.assertEqual(st.get("queue")["initialized"], False)
        self.assertEqual(st.post("queue/work")[0], 200)
        Queue.dispatch("x")
        self.assertEqual(st.get("queue")["initialized"], True)

    def test_a_queue_whose_database_is_not_there(self) -> None:
        Queue.use_database("elsewhere")
        self.assertEqual(Studio(self.app()).get("queue"), {"connected": False, "initialized": False, "stats": None, "jobs": [], "failed": [], "progress": []})

    def test_a_server_that_is_away(self) -> None:
        def away() -> Connection:
            raise ConnectionError(f"can't connect to {SECRET_ADDRESS}")

        self.open("default")
        Db.register(away, name="closed")
        st = Studio(self.app())
        for action, body in ACTIONS:
            _, out = self.ask(st, action, body, "closed")
            self.assertEqual(out["error"], "can't connect to postgresql://••••••••@db.internal:5432/x", action)
        self.assertEqual(self.ask(st, "db/tables")[1]["connected"], True)


THINGS = '''from lyn import Db


def up(schema, db):
    schema.create("things", lambda t: (t.id(), t.string("note")))
    Db.table("things").insert({"note": "a"})
    Db.connection("default").execute("INSERT INTO things (note) VALUES ('b')")
    with Db.connection().transaction():
        Db.connection().execute("INSERT INTO things (note) VALUES ('c')")
    db.execute("INSERT INTO things (note) VALUES ('d')")


def down(schema, db):
    schema.drop("things")
'''


class MigrationsTest(ConnectionsCase):
    def test_the_default_database_stays_as_it_was(self) -> None:
        self.open("default", "reports")
        Db.connection().execute("CREATE TABLE things (id INTEGER, note TEXT)")
        Db.connection().execute("INSERT INTO things VALUES (1, 'of the app')")
        st = self.with_migrations(**{"001_things_dot_py": THINGS, "002_more_dot_sql": "CREATE TABLE more (id INTEGER);\n-- down\nDROP TABLE more;"})
        before = self.dump("default")
        _, listed = self.ask(st, "migrations", None, "reports")
        self.assertEqual((listed["runnable"], [m["status"] for m in listed["migrations"]], Db.connection("reports").tables()), (True, ["pending"] * 2, []))
        status, ran = self.ask(st, "migrations/run", {}, "reports")
        self.assertEqual(status, 200, ran)
        self.assertEqual((ran["applied"], [m["status"] for m in ran["migrations"]]), (["001_things", "002_more"], ["ran"] * 2))
        self.assertEqual([r["note"] for r in Db.connection("reports").query("SELECT note FROM things ORDER BY id")], ["a", "b", "c", "d"])
        self.assertEqual(self.dump("default"), before)
        self.assertEqual([m["status"] for m in self.ask(st, "migrations")[1]["migrations"]], ["pending"] * 2)
        self.assertEqual(self.ask(st, "migrations/run", {}, "reports")[1]["applied"], [])
        self.assertEqual(self.ask(st, "migrations/rollback", {}, "reports")[1]["rolledBack"], ["002_more", "001_things"])
        self.assertEqual((Db.connection("reports").tables(), self.dump("default")), (["_lyn_migrations"], before))
        self.assertEqual(self.ask(st, "migrations/rollback", {})[1]["rolledBack"], [])
        self.assertEqual(Db.table("things").first(), {"id": 1, "note": "of the app"})

    def test_the_queue_and_live_events_in_one(self) -> None:
        """They know for which connection they made their tables: it must be the one that was really used."""
        self.open("default", "reports", "other")
        Queue.use_database()
        LiveHub.use_database()
        st = self.with_migrations(**{"001_queue_dot_py": 'from lyn import LiveHub, Queue\n\n\ndef up(schema, db):\n    Queue.dispatch("hello")\n    LiveHub.notify("hello")\n\n\ndef down(schema, db):\n    pass\n'})

        def made(name: str) -> int:
            return len({"_lyn_live_events", "lyn_jobs", "_lyn_jobs"} & set(Db.connection(name).tables()))

        self.assertEqual(self.ask(st, "migrations/run", {}, "reports")[0], 200)
        self.assertEqual((made("reports"), made("default")), (2, 0))
        Queue.dispatch("hello")
        LiveHub.notify("hello")
        self.assertEqual(made("default"), 2)
        self.assertEqual(self.ask(st, "migrations/run", {}, "other")[1]["applied"], ["001_queue"])
        self.assertEqual((made("other"), [e["channel"] for e in st.get("live")["events"]].count("hello")), (2, 1))

    def test_one_that_fails(self) -> None:
        self.open("default", "reports")
        st = self.with_migrations(**{"001_ok_dot_sql": "CREATE TABLE first (id INTEGER)", "002_bad_dot_py": f"def up(schema, db):\n    raise RuntimeError({SECRET_ADDRESS + ' gone'!r})\n"})
        self.assertEqual(self.ask(st, "migrations/run", {}, "reports"), (500, {"error": "Migration 002_bad: postgresql://••••••••@db.internal:5432/x gone"}))
        Db.connection().execute("CREATE TABLE after_it (id INTEGER)")  # the default connection is itself again
        self.assertEqual((Db.connection().tables(), Db.connection("reports").tables()), (["after_it"], ["_lyn_migrations", "first"]))


class AsDefaultTest(ConnectionsCase):
    def setUp(self) -> None:
        super().setUp()
        self.open("default", "a", "b")

    @staticmethod
    def which(name: str = "default") -> str:
        return os.path.basename(Db.connection(name).query("PRAGMA database_list")[0]["file"])[: -len(".sqlite")]

    def test_what_stands_for_what(self) -> None:
        with Db.as_default("a"):
            self.assertEqual((self.which(), self.which("default"), self.which("a"), self.which("b")), ("a", "a", "a", "b"))
            with Db.as_default("b"):
                self.assertEqual(self.which(), "b")
            with Db.as_default("default"):
                self.assertEqual(self.which(), "a")
            with Db.connection().transaction():
                self.assertEqual((Db.in_transaction(), Db.in_transaction("a"), Db.in_transaction("b")), (True, True, False))
        with self.assertRaises(ZeroDivisionError), Db.as_default("a"):
            raise ZeroDivisionError
        self.assertEqual((self.which(), Db.in_transaction()), ("default", False))
        with Db.as_default("nowhere"):
            self.assertFalse(Db.has_connection())
            with self.assertRaises(DbError):
                Db.connection()

    def test_only_here(self) -> None:
        seen: list[str] = []
        with Db.as_default("a"):
            other = threading.Thread(target=lambda: seen.append(self.which()))
            other.start()
            other.join()
        self.assertEqual(seen, ["default"])

    def test_what_studio_logs(self) -> None:
        """The profiler names the connection that a query really went to."""
        from lyn.db import record_queries, recorded_queries, stop_recording

        token = record_queries()
        try:
            with Db.as_default("a"):
                Db.connection().query("SELECT 1")
            self.assertEqual([q["connection"] for q in recorded_queries()], ["a"])
        finally:
            stop_recording(token)

    def test_the_migrator_by_itself(self) -> None:
        folder = os.path.dirname(self.write("m/001_x.sql", "CREATE TABLE x (id INTEGER)"))
        Migrator(Db.connection("b")).run_dir(folder)
        self.assertEqual((Db.connection("b").tables(), Db.connection().tables()), (["_lyn_migrations", "x"], []))


if __name__ == "__main__":
    unittest.main()
