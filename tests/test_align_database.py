"""The query builder, models, schema builder and migrations, on SQLite and, when the environment names a server, on
PostgreSQL and MySQL/MariaDB:

    LYN_TEST_POSTGRES="host=127.0.0.1 port=5432 user=postgres dbname=lyn_test"
    LYN_TEST_MYSQL="host=127.0.0.1 port=3306 user=root password= database=lyn_test"

Each server test makes its tables anew (dropping those of the last run) in that database.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from lyn import Auth, Db, Live, Permissions, Queue
from lyn._dialects import placeholders
from lyn.migrations import statements

TABLES = ("post_tags", "comments", "posts", "tags", "users", "settings", "notes", "_lyn_migrations", "things", "renamed")


def tables(schema: Any) -> None:
    def users(t: Any) -> None:
        t.id()
        t.string("name")
        t.string("password").default("secret-hash")

    def posts(t: Any) -> None:
        t.id()
        t.foreign_id("user_id").nullable().constrained().cascade_on_delete()
        t.string("title", 140)
        t.string("status", 20).default("draft").index()
        t.integer("views").default(0)
        t.boolean("pinned").default(False)
        t.json("meta").nullable()
        t.decimal("price", 8, 2).nullable()
        t.timestamps()
        t.soft_deletes()

    def comments(t: Any) -> None:
        t.id()
        t.foreign_id("post_id").constrained()
        t.foreign_id("user_id").nullable()
        t.text("body")

    schema.create("users", users)
    schema.create("posts", posts)
    schema.create("comments", comments)
    schema.create("tags", lambda t: (t.id(), t.string("name").unique()))
    schema.create("post_tags", lambda t: (t.foreign_id("post_id"), t.foreign_id("tag_id"), t.unique("post_id", "tag_id")))
    schema.create("settings", lambda t: (t.string("key", 50).unique(), t.string("value"), t.integer("n").default(0)))


class User(Db.Model):
    guarded = ()
    posts = Db.has_many()


class Post(Db.Model):
    fillable = ("title", "status", "user_id", "meta", "price", "pinned")
    casts = {"meta": "json", "pinned": "bool", "price": "decimal", "created_at": "datetime"}
    soft_deletes = True
    timestamps = True
    user = Db.belongs_to()
    comments = Db.has_many()
    first_comment = Db.has_one("Comment")
    tags = Db.has_many(through="post_tags")


class Comment(Db.Model):
    guarded = ()
    author = Db.belongs_to(User, foreign_key="user_id")


class Tag(Db.Model):
    guarded = ()


class DatabaseCases:
    """The same tests for each database."""

    def open(self) -> Any:
        raise NotImplementedError

    def setUp(self) -> None:
        Db.reset()
        Live.reset()
        self.conn = self.open()
        for name in TABLES:
            self.conn.execute(f"DROP TABLE IF EXISTS {self.conn.quote_ident(name)}")
        tables(Db.schema())

    def tearDown(self) -> None:
        if self.conn.native is not None:
            self.conn.native.close()
        Db.reset()
        Live.reset()

    def seed(self) -> None:
        self.ada = Db.table("users").insert({"name": "Ada"})
        self.bob = Db.table("users").insert({"name": "Bob"})
        self.ids = [
            Db.table("posts").insert({"title": t, "user_id": u, "views": v, "status": s})
            for t, u, v, s in (("One", self.ada, 5, "draft"), ("Two", self.ada, 50, "live"), ("Three", self.bob, 7, "live"))
        ]
        for post, user, body in ((0, self.bob, "first"), (0, self.ada, "second"), (2, self.bob, "third")):
            Db.table("comments").insert({"post_id": self.ids[post], "user_id": user, "body": body})

    # --- query builder ---

    def test_insert_gives_the_new_id(self) -> None:
        first = Db.table("users").insert({"name": "Ada"})
        self.assertGreater(first, 0)
        self.assertEqual(Db.table("users").insert({"name": "Bob"}), first + 1)
        self.assertEqual(Db.table("users").insert({"id": 900, "name": "Cy"}), 900)
        Db.table("settings").insert({"key": "a", "value": "1"})  # a table without an id
        self.assertEqual(Db.table("settings").count(), 1)

    def test_wheres(self) -> None:
        self.seed()
        posts = lambda: Db.table("posts").order_by("id")  # noqa: E731
        names = lambda q: q.pluck("title")  # noqa: E731
        self.assertEqual(names(posts().where("views", ">=", 7)), ["Two", "Three"])
        self.assertEqual(names(posts().where({"status": "live", "user_id": self.bob})), ["Three"])
        self.assertEqual(names(posts().where({"title": ["One", "Two"]})), ["One", "Two"])
        self.assertEqual(names(posts().where("status", "draft").or_where("views", 7)), ["One", "Three"])
        grouped = posts().where("status", "live").where(lambda q: q.where("views", "<", 10).or_where("title", "One"))
        self.assertEqual(names(grouped), ["Three"])
        self.assertEqual(names(posts().where_not_in("title", ["One"])), ["Two", "Three"])
        self.assertEqual(names(posts().where("title", "not in", ["One", "Two"])), ["Three"])
        self.assertEqual(names(posts().where_not_in("title", [])), ["One", "Two", "Three"])
        self.assertEqual(names(posts().where("deleted_at", None).where("title", "LIKE", "T%")), ["Two", "Three"])
        self.assertEqual(names(posts().where_not_null("deleted_at")), [])
        self.assertEqual(posts().where("deleted_at", "!=", None).count(), 0)
        for op in ("IS", "= 1 OR 1 =", "INVALID"):
            with self.assertRaises(Db.Error):
                posts().where("title", op, "x")

    def test_joins_groups_and_aggregates(self) -> None:
        self.seed()
        rows = (
            Db.table("posts").join("users", "users.id", "=", "posts.user_id").select("posts.title", "users.name AS author")
            .where("users.name", "Ada").order_by("posts.id").get()
        )
        self.assertEqual(rows, [{"title": "One", "author": "Ada"}, {"title": "Two", "author": "Ada"}])
        Db.table("posts").insert({"title": "Nobody's"})
        left = Db.table("posts").left_join("users", "users.id", "=", "posts.user_id").where("users.id", None)
        self.assertEqual(left.pluck("posts.title"), ["Nobody's"])
        grouped = (
            Db.table("posts").where_not_null("user_id").select("user_id", "COUNT(*) AS n", "SUM(views) AS views")
            .group_by("user_id").having("COUNT(*)", ">", 1)
        )
        self.assertEqual([(r["user_id"], r["n"], int(r["views"])) for r in grouped.get()], [(self.ada, 2, 55)])
        self.assertEqual(grouped.count(), 1)
        posts = Db.table("posts")
        self.assertEqual((int(posts.sum("views")), posts.min("views"), posts.max("views")), (62, 0, 50))
        self.assertEqual(float(Db.table("posts").where("user_id", self.ada).avg("views")), 27.5)
        self.assertEqual(Db.table("posts").select("status").distinct().count(), 2)
        for bad in (lambda: posts.join("users", "a", "OR", "b"), lambda: posts.sum("*"), lambda: posts.having("a", "IN", 1)):
            with self.assertRaises(Db.Error):
                bad()

    def test_reading_parts(self) -> None:
        self.seed()
        self.assertEqual(Db.table("posts").pluck("views", key="title"), {"One": 5, "Two": 50, "Three": 7})
        self.assertEqual(Db.table("posts").order_by("views", "desc").value("title"), "Two")
        self.assertIsNone(Db.table("posts").where("id", -1).value("title"))
        page = Db.table("posts").order_by("id").paginate(2, 2)
        self.assertEqual(([r["title"] for r in page["rows"]], page["total"], page["pages"]), (["Three"], 3, 2))
        self.assertEqual(Db.table("posts").order_by("id").offset(1).pluck("title"), ["Two", "Three"])

    def test_writes(self) -> None:
        self.seed()
        q = Db.table("posts").where("id", self.ids[0])
        self.assertEqual((q.increment("views"), q.decrement("views", 3, {"status": "seen"})), (1, 1))
        self.assertEqual((q.first()["views"], q.first()["status"]), (3, "seen"))
        self.assertEqual(Db.table("posts").where("status", "live").update({"status": "old"}), 2)
        settings = Db.table("settings")
        self.assertEqual(settings.upsert({"key": "theme", "value": "dark"}, "key"), 1)
        rows = [{"key": "theme", "value": "light", "n": 1}, {"key": "lang", "value": "en", "n": 2}]
        self.assertEqual(settings.upsert(iter(rows), ["key"], update=["value"]), 2)
        self.assertEqual(Db.table("settings").pluck("value", key="key"), {"theme": "light", "lang": "en"})
        self.assertEqual(Db.table("settings").where("key", "theme").value("n"), 0)
        self.assertEqual(Db.table("settings").insert_many([{"key": "a", "value": "1"}, {"key": "b", "value": "2"}]), 2)
        self.assertEqual(Db.table("settings").count(), 4)
        for bad in (
            lambda: Db.table("posts").limit(1).delete(),
            lambda: Db.table("posts").join("users", "users.id", "=", "posts.user_id").update({"views": 1}),
            lambda: Db.table("posts").having("views", ">", 1).delete(),
            lambda: settings.upsert([{"key": "a"}, {"value": "b"}], "key"),
            lambda: settings.upsert({"value": "b"}, "key"),
        ):
            with self.assertRaises(Db.Error):
                bad()
        self.assertEqual(Db.table("posts").count(), 3)

    def test_transactions_and_savepoints(self) -> None:
        class Stop(Exception):
            pass

        with Db.transaction():
            Db.table("users").insert({"name": "kept"})
            with self.assertRaises(Stop):
                with Db.transaction():
                    Db.table("users").insert({"name": "undone"})
                    raise Stop
            Db.table("users").where("name", "kept").lock_for_update().first()
        self.assertEqual(Db.table("users").pluck("name"), ["kept"])
        with self.assertRaises(Stop):
            with Db.transaction():
                Db.table("users").insert({"name": "undone"})
                raise Stop
        with self.assertRaises(Exception):
            Db.connection().execute("SELECT * FROM no_such_table")
        self.assertEqual(Db.table("users").count(), 1)  # the failed statement didn't leave the connection broken
        with self.assertRaises(Db.Error):
            Db.table("users").lock_for_update()

    def test_text_that_looks_like_a_placeholder(self) -> None:
        Db.table("users").insert({"name": "50% off? it's %s"})
        rows = Db.connection().query("SELECT name FROM users WHERE name LIKE '50%?%' AND name <> ?", ["x"])
        self.assertEqual(rows, [{"name": "50% off? it's %s"}])
        self.assertEqual(Db.connection().query("SELECT name FROM users WHERE name LIKE '50%'"), rows)

    def test_tables_and_columns(self) -> None:
        self.assertTrue(Db.has_table("posts"))
        self.assertFalse(Db.has_table("nothing"))
        self.assertEqual([c["name"] for c in Db.columns("tags")], ["id", "name"])
        schema = Db.schema()
        schema.table("tags", lambda t: (t.string("color", 9).default("red"), t.string("code").nullable().unique(), t.timestamps()))
        self.assertTrue(schema.has_column("tags", "color"))
        Db.table("tags").insert({"name": "a", "code": "x"})
        self.assertEqual(Db.table("tags").first()["color"], "red")
        with self.assertRaises(Exception):
            Db.table("tags").insert({"name": "b", "code": "x"})
        schema.table("tags", lambda t: t.drop_column("color"))
        self.assertFalse(schema.has_column("tags", "color"))
        schema.create("things", lambda t: (t.id(), t.string("q").default("it's \\ ?"), t.big_integer("n"), t.float("f"), t.date("d")))
        schema.rename("things", "renamed")
        Db.table("renamed").insert({"n": 2**40, "f": 1.5, "d": "2026-12-18"})
        row = Db.table("renamed").first()
        self.assertEqual((row["q"], row["n"], row["f"], str(row["d"])), ("it's \\ ?", 2**40, 1.5, "2026-12-18"))
        schema.drop("renamed")
        self.assertFalse(schema.has_table("renamed"))

    # --- models ---

    def test_relations_load_with_one_query_each(self) -> None:
        self.seed()
        asked: list[str] = []
        real = self.conn.query
        self.conn.query = lambda sql, params=(): (asked.append(sql), real(sql, params))[1]  # type: ignore[method-assign]
        for i, name in enumerate(("red", "blue")):
            tag = Tag.create({"name": name})["id"]
            Db.table("post_tags").insert({"post_id": self.ids[0], "tag_id": tag})
        asked.clear()
        posts = Post.with_("user", "comments.author", "first_comment", "tags").order_by("id").get()
        self.assertEqual(len(asked), 6)
        one, two, three = posts
        self.assertEqual((one["user"]["name"], three["user"]["name"]), ("Ada", "Bob"))
        self.assertEqual([(c["body"], c["author"]["name"]) for c in one["comments"]], [("first", "Bob"), ("second", "Ada")])
        self.assertEqual((two["comments"], two["first_comment"]), ([], None))
        self.assertEqual(sorted(t["name"] for t in one["tags"]), ["blue", "red"])
        self.assertNotIn("password", one["user"])
        self.assertNotIn("lyn_pivot_key", one["tags"][0])
        self.assertEqual(Post.related(one, "comments").where("body", "second").count(), 1)
        self.assertEqual(Post.related(one, "user").first()["name"], "Ada")
        self.assertEqual(Post.related(one, "tags").count(), 2)
        self.assertEqual([p["title"] for p in User.with_("posts").where("name", "Ada").first()["posts"]], ["One", "Two"])
        with self.assertRaisesRegex(Db.Error, "no relation writer"):
            Post.with_("writer").get()
        with self.assertRaisesRegex(Db.Error, "user_id"):
            Post.with_("user").select("title").get()

    def test_hidden_columns_never_leave_the_model(self) -> None:
        ada = User.create({"name": "Ada", "password": "hash"})
        self.assertEqual(sorted(ada), ["id", "name"])
        for row in (User.find(ada["id"]), User.all()[0], User.where("name", "Ada").select("*").first(),
                    User.where("name", "Ada").select("name", "password AS x").first()):
            self.assertNotIn("hash", row.values())
        for leak in (lambda: User.query().pluck("password"), lambda: User.query().max("users.password"),
                     lambda: User.query().select("MAX(password)").get()):
            with self.assertRaises(Db.Error):
                leak()
        self.assertEqual(Db.table("users").first()["password"], "hash")
        Auth.configure(password_column="name")
        try:
            self.assertEqual(sorted(User.find(ada["id"])), ["id"])
        finally:
            Auth.reset()

    def test_casts_timestamps_and_edit(self) -> None:
        post = Post.create({"title": " Hi ", "meta": {"a": [1]}, "price": "9.50", "pinned": True})
        self.assertEqual((post["meta"], post["price"], post["pinned"]), ({"a": [1]}, Decimal("9.50"), True))
        self.assertIsInstance(post["created_at"], datetime)
        self.assertLess(abs((datetime.now(timezone.utc).replace(tzinfo=None) - post["created_at"]).total_seconds()), 30)
        Live.channel("posts")
        heard = lambda: len(Live.recent_events())  # noqa: E731
        with Post.edit(post["id"]) as row:
            row["meta"]["a"].append(2)
            row["title"] = row["title"].strip()
        self.assertEqual((Post.find(post["id"])["meta"], Post.find(post["id"])["title"]), ({"a": [1, 2]}, "Hi"))
        self.assertEqual(heard(), 1)
        with Post.edit(post["id"]) as row:
            row["title"] = "Hi"
        self.assertEqual(heard(), 1)  # nothing changed, so nothing was written
        self.assertEqual(Post.changes({"a": 1, "b": 2}, {"a": 1, "b": 3}), {"b": (2, 3)})
        with self.assertRaises(Db.Error):
            with Post.edit(-1):
                pass

    def test_soft_deletes(self) -> None:
        self.seed()
        Post.destroy(self.ids[0])
        self.assertEqual(Post.query().count(), 2)
        self.assertIsNone(Post.find(self.ids[0]))
        # An OR in the app's own conditions doesn't let it back in
        self.assertEqual(Post.where("title", "One").or_where("title", "Two").pluck("title"), ["Two"])
        self.assertEqual(Post.only_trashed().pluck("title"), ["One"])
        self.assertEqual(Post.with_trashed().count(), 3)
        self.assertEqual(Post.restore(self.ids[0])["title"], "One")
        Db.table("comments").delete()
        Post.force_delete(self.ids[0])
        self.assertEqual(Db.table("posts").count(), 2)
        with self.assertRaises(Db.Error):
            Tag.restore(1)

    # --- live ---

    def test_writes_tell_registered_channels_after_commit(self) -> None:
        events = lambda: [(e["channel"], e["payload"]) for e in reversed(Live.recent_events(50))]  # noqa: E731
        Db.table("tags").insert({"name": "quiet"})
        self.assertEqual(events(), [])
        Live.channel("tags")
        with Db.transaction():
            tag = Db.table("tags").insert({"name": "a"})
            Db.table("tags").where("id", tag).update({"name": "b"})
            self.assertEqual(events(), [])
        self.assertEqual(events(), [("tags", None)])
        Db.table("tags").where("id", tag).delete()
        Db.table("tags").where("id", -1).delete()  # no row changed
        self.assertEqual(len(events()), 2)
        try:
            with Db.transaction():
                Db.table("tags").insert({"name": "c"})
                raise KeyError
        except KeyError:
            pass
        self.assertEqual(len(events()), 2)
        Tag.create({"name": "model"})
        self.assertEqual(len(events()), 3)

    def test_roles_and_groups_work_on_this_database(self) -> None:
        names = [v for k, v in vars(Permissions).items() if k.startswith("TABLE_")]
        for name in names:
            self.conn.execute(f"DROP TABLE IF EXISTS {self.conn.quote_ident(name)}")
        Permissions.reset()
        self.addCleanup(Permissions.reset)
        Permissions.ensure_tables()
        role = Permissions.create_role("Editor", permissions=["posts.edit"])
        Permissions.create_role("Viewer", permissions=["posts.view"])
        user = {"id": 7}
        self.assertFalse(Permissions.allowed("posts.edit", user))
        Permissions.set_user_roles(7, [role["id"]])
        self.assertTrue(Permissions.allowed("posts.edit", user))
        self.assertFalse(Permissions.allowed("posts.view", user))
        for name in names:
            self.conn.execute(f"DROP TABLE IF EXISTS {self.conn.quote_ident(name)}")

    # --- migrations ---

    def test_migration_files_run_roll_back_and_tell_their_state(self) -> None:
        folder = tempfile.mkdtemp(prefix="lyn_migrations_")
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)

        def write(name: str, text: str) -> None:
            with open(os.path.join(folder, name), "w", encoding="utf-8") as fh:
                fh.write(text)

        write("001_notes.py", 'def up(schema, db):\n    schema.create("notes", lambda t: (t.id(), t.string("body")))\n'
              '    db.table("notes").insert({"body": "seed"})\n\ndef down(schema, db):\n    schema.drop("notes")\n')
        write("002_more.sql", "INSERT INTO notes (body) VALUES ('a;b'); -- one; two\nINSERT INTO notes (body) VALUES ('c');\n"
              "-- down\nDELETE FROM notes WHERE body IN ('a;b', 'c');\n")
        migrator = Db.Migrator()
        self.assertEqual([r["applied_at"] for r in migrator.status(folder)], [None, None])
        self.assertEqual(migrator.run_dir(folder), ["001_notes", "002_more"])
        self.assertEqual(migrator.run_dir(folder), [])
        self.assertEqual(Db.table("notes").order_by("id").pluck("body"), ["seed", "a;b", "c"])
        write("003_empty.sql", "INSERT INTO notes (body) VALUES ('d')")
        self.assertEqual(migrator.run_dir(folder), ["003_empty"])
        self.assertEqual([r["batch"] for r in migrator.status(folder)], [1, 1, 2])
        with self.assertRaisesRegex(Db.Error, "no down part"):
            migrator.rollback(folder)
        write("003_empty.sql", "INSERT INTO notes (body) VALUES ('d')\n-- down\nDELETE FROM notes WHERE body = 'd'")
        self.assertEqual(migrator.rollback(folder), ["003_empty"])
        self.assertEqual(migrator.rollback(folder), ["002_more", "001_notes"])
        self.assertFalse(Db.has_table("notes"))


class SqliteTest(DatabaseCases, unittest.TestCase):
    def open(self) -> Any:
        return Db.connect(":memory:", foreign_keys=True)

    def test_foreign_keys_cascade(self) -> None:
        self.seed()
        Db.table("comments").delete()
        Db.table("users").where("id", self.ada).delete()
        self.assertEqual(Db.table("posts").count(), 1)

    def test_a_failed_migration_leaves_nothing(self) -> None:
        with self.assertRaises(sqlite3.Error):
            Db.Migrator().run([("x", "CREATE TABLE notes (id INTEGER); INSERT INTO nothing VALUES (1)")])
        self.assertFalse(Db.has_table("notes"))
        self.assertEqual(Db.table("_lyn_migrations").count(), 0)

    def test_a_table_of_an_older_version_gets_batches(self) -> None:
        self.conn.execute("CREATE TABLE _lyn_migrations (name TEXT PRIMARY KEY, applied_at TEXT NOT NULL)")
        Db.table("_lyn_migrations").insert({"name": "old", "applied_at": "x"})
        self.assertEqual(Db.Migrator().run([("old", "nonsense"), ("new", "CREATE TABLE notes (id INTEGER)")]), ["new"])
        self.assertEqual([r["batch"] for r in Db.Migrator().status("/nowhere")], [2, 1])


def _options(var: str) -> dict[str, str]:
    pairs = (p.partition("=") for p in os.environ.get(var, "").split())
    return {k: v for k, _, v in pairs}


class ServerCases(DatabaseCases):
    def connect(self) -> Any:
        raise NotImplementedError

    def open(self) -> Any:
        return Db.connect(native=self.connect())

    def test_a_driver_in_autocommit_mode_keeps_transactions(self) -> None:
        native = self.connect()
        native.autocommit(True) if callable(getattr(native, "autocommit", None)) else setattr(native, "autocommit", True)
        other = Db.connect(native=native, name="auto")
        with self.assertRaises(KeyError):
            with other.transaction():
                other.table("users").insert({"name": "undone"})
                raise KeyError
        with other.transaction():
            other.table("users").insert({"name": "kept"})
        native.close()
        self.assertEqual(Db.table("users").pluck("name"), ["kept"])

    def test_reads_see_what_others_committed(self) -> None:
        self.assertEqual(Db.table("users").count(), 0)
        native = self.connect()
        Db.connect(native=native, name="other").table("users").insert({"name": "x"})
        native.close()
        self.assertEqual(Db.table("users").count(), 1)

    def test_a_raw_begin_waits_for_its_commit(self) -> None:
        Live.channel("users")
        self.conn.execute("BEGIN")
        Db.table("users").insert({"name": "x"})
        self.assertTrue(Db.in_transaction())
        self.conn.execute("ROLLBACK")
        self.assertEqual((Db.table("users").count(), Live.recent_events()), (0, []))

    def test_queue_and_live_events_in_tables(self) -> None:
        for name in ("_lyn_jobs", "_lyn_live_events"):
            self.conn.execute(f"DROP TABLE IF EXISTS {self.conn.quote_ident(name)}")
        self.addCleanup(Queue.reset)
        Queue.use_database()
        Live.use_database()
        Live.channel("jobs")
        Queue.define("echo", lambda payload, job: payload)
        with Db.transaction():
            first = Queue.dispatch("echo", {"text": "é" * 40_000}, unique_key="k" * 500)
            self.assertEqual(Queue.dispatch("echo", unique_key="k" * 500), first)
            Queue.manager()._with_key = lambda key, real=Queue.manager()._with_key, n=[]: (n.append(1), len(n) > 1 and real(key) or None)[1]
            self.assertEqual(Queue.dispatch("echo", unique_key="k" * 500), first)
            self.assertEqual(Live.cursor(), 0)
        self.assertEqual(Queue.work_next()["result"], {"text": "é" * 40_000})
        self.assertIsNone(Queue.work_next())
        events = Live.events_since(0, ["jobs"])["events"]
        self.assertEqual([e["payload"]["status"] for e in events], ["queued", "running", "completed"])
        self.assertGreater(events[0]["id"], (time.time() - 60) * 1000)  # a new table's numbers begin at the clock

    def test_two_at_once_both_count(self) -> None:
        self.seed()
        natives = [self.connect() for _ in range(2)]
        conns = [Db.connect(native=n, name=f"t{i}") for i, n in enumerate(natives)]

        def add(conn: Any) -> None:
            for _ in range(20):
                with conn.transaction():
                    row = conn.table("posts").where("id", self.ids[0]).lock_for_update().first()
                    conn.table("posts").where("id", self.ids[0]).update({"views": row["views"] + 1})

        threads = [threading.Thread(target=add, args=(c,)) for c in conns]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        for n in natives:
            n.close()
        self.assertEqual(Db.table("posts").where("id", self.ids[0]).value("views"), 45)


@unittest.skipUnless(os.environ.get("LYN_TEST_POSTGRES"), "LYN_TEST_POSTGRES isn't set")
class PostgresTest(ServerCases, unittest.TestCase):
    def connect(self) -> Any:
        import psycopg

        return psycopg.connect(**_options("LYN_TEST_POSTGRES"))

    def test_json_question_mark_operator(self) -> None:
        self.assertEqual(self.conn.query("SELECT 1 AS ok WHERE '{\"a\": 1}'::jsonb ?? ?", ["a"]), [{"ok": 1}])


@unittest.skipUnless(os.environ.get("LYN_TEST_POSTGRES"), "LYN_TEST_POSTGRES isn't set")
class Psycopg2Test(ServerCases, unittest.TestCase):
    def connect(self) -> Any:
        try:
            import psycopg2
        except ImportError:
            raise unittest.SkipTest("psycopg2 isn't installed") from None
        return psycopg2.connect(**_options("LYN_TEST_POSTGRES"))


@unittest.skipUnless(os.environ.get("LYN_TEST_MYSQL"), "LYN_TEST_MYSQL isn't set")
class MysqlTest(ServerCases, unittest.TestCase):
    def connect(self) -> Any:
        import pymysql

        opts: dict[str, Any] = _options("LYN_TEST_MYSQL")
        return pymysql.connect(**{**opts, "port": int(opts.get("port", 3306))})


class DialectTest(unittest.TestCase):
    def test_placeholders(self) -> None:
        sql = "SELECT '?', \"a?\" FROM t -- ?\nWHERE a = ? AND b LIKE 'x%' AND c ?? ?"
        want = "SELECT '?', \"a?\" FROM t -- ?\nWHERE a = %s AND b LIKE 'x%%' AND c ? %s"
        self.assertEqual(placeholders(sql, "postgres", "pyformat"), want)
        self.assertEqual(placeholders("a = %s", "mysql", "format"), "a = %s")
        self.assertEqual(placeholders("a = ?", "sqlite", "qmark"), "a = ?")

    def test_a_wrapped_driver_names_its_dialect(self) -> None:
        class Wrapper:
            def cursor(self) -> Any:
                raise AssertionError

        self.assertEqual(Db.Connection(native=Wrapper()).dialect, "sqlite")
        conn = Db.Connection(native=Wrapper(), dialect="mysql")
        self.assertEqual((conn.dialect, conn.paramstyle, conn.quote_ident("a b`")), ("mysql", "format", "`ab`"))
        with self.assertRaises(Db.Error):
            Db.Connection(native=Wrapper(), dialect="oracle")

    def test_statements(self) -> None:
        trigger = "CREATE TRIGGER t AFTER INSERT ON a BEGIN UPDATE a SET n = CASE WHEN 1 THEN 2 END; DELETE FROM b; END"
        self.assertEqual(statements(f"SELECT ';'; -- a;\n{trigger};\nSELECT 2;"), ["SELECT ';'", trigger, "SELECT 2"])


if __name__ == "__main__":
    unittest.main()
