"""`lynpy`: presets, make:, migrate, queue:, schedule:, build, split:plan, and how options are read."""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from lyn import App, AppTester, Auth, Db, LiveHub, Middleware, Queue, Schedule, Service
from lyn.cli import Cli
from lyn.scaffold import Crud, Field, ScaffoldError, crud_page, parse_fields
from lyn.split import PACKAGE_ROOT


class CliTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(os.path.realpath(tmp.name), "shop")
        self.addCleanup(tmp.cleanup)
        for part in (Db, Queue, Schedule, Auth, LiveHub, Service, Middleware):
            self.addCleanup(part.reset)
        self.addCleanup(lambda path: sys.path.__setitem__(slice(None), path), list(sys.path))
        self.addCleanup(lambda: [sys.modules.pop(m) for m in list(sys.modules) if m == "app" or m.startswith("app.")])
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("LYN_APP_SECRET", None)

    def lynpy(self, *args: str, code: int = 0) -> str:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            got = Cli.run(list(args))
        self.assertEqual(got, code, out.getvalue() + err.getvalue())
        return err.getvalue() if code else out.getvalue()

    def write(self, name: str, text: str) -> None:
        path = os.path.join(self.root, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)

    def read(self, name: str) -> str:
        with open(os.path.join(self.root, name), encoding="utf-8") as fh:
            return fh.read()

    def client(self) -> AppTester:
        return AppTester(App.from_config(self.root))

    # --- options -------------------------------------------------------------------

    def test_a_flag_never_takes_the_folder_and_a_typo_is_an_error(self) -> None:
        self.lynpy("new", self.root)
        self.assertIn('"pages"', self.lynpy("list", "--json", self.root))
        self.assertIn("no option --jsn", self.lynpy("list", "--jsn", self.root, code=1))
        self.assertIn("needs a value", self.lynpy("serve", self.root, "--port", code=1))
        self.assertIn("is a number", self.lynpy("serve", self.root, "--port=80a", code=1))
        self.assertIn("takes no value", self.lynpy("queue:work", "--once=yes", code=1))
        self.assertIn("Usage: lynpy check", self.lynpy("check", self.root, self.root, code=1))
        self.assertIn("--replicas and --split-port go with --split", self.lynpy("serve", self.root, "--replicas=2", code=1))
        self.assertIn("Unknown command srve", self.lynpy("srve", code=1))

    # --- new -----------------------------------------------------------------------

    def test_api_preset(self) -> None:
        self.assertIn("Unknown preset", self.lynpy("new", self.root, "--preset=blog", code=1))
        self.assertFalse(os.path.exists(self.root))
        self.lynpy("new", self.root, "--api")
        self.client().get("/api/echo/7?q=x").assert_ok().assert_json_path("id", 7).assert_json_path("q", "x")

    def test_saas_preset_signs_up_in_and_out(self) -> None:
        self.lynpy("new", "--saas", self.root)
        self.assertIn("create_users", self.lynpy("migrate", self.root))
        self.assertEqual(os.stat(os.path.join(self.root, ".env")).st_mode & 0o777, 0o600)
        http = self.client()
        self.assertEqual(http.get("/dashboard").assert_status(302).header("location"), "/login")
        form = {"name": "Ada", "email": " Ada@Example.com ".strip(), "password": "correct horse"}
        self.assertEqual(http.post("/register", form).assert_status(302).header("location"), "/dashboard")
        http.get("/dashboard").assert_ok().assert_see("ada@example.com")
        self.assertIn("error=taken", http.post("/register", form).header("location"))
        http.post("/logout", {}).assert_status(302)
        self.assertEqual(http.get("/dashboard").assert_status(302).header("location"), "/login")
        self.assertIn("error=1", http.post("/login", {**form, "password": "wrong"}).header("location"))
        self.assertEqual(http.post("/login", form).header("location"), "/dashboard")
        # Again in the same folder: nothing of it is written over
        secret = self.read(".env")
        self.assertIn("holds files already", self.lynpy("new", self.root, "--saas", code=1))
        self.assertEqual(self.read(".env"), secret)
        migrations = os.listdir(os.path.join(self.root, "database", "migrations"))
        self.assertEqual(len([f for f in migrations if f.endswith(".py")]), 2)

    # --- make: and migrate ------------------------------------------------------------

    def test_make_page_component_model_and_migrations(self) -> None:
        self.lynpy("new", self.root, "--saas")
        self.lynpy("make:page", "admin/report_list", self.root)
        self.lynpy("make:component", "badge", self.root)
        self.lynpy("make:model", "BlogPost", self.root)
        self.lynpy("make:migration", "create_blog_posts", self.root)
        self.lynpy("make:migration", "create_tags", self.root, "--sql")
        self.lynpy("make:migration", "Add color!", self.root)
        self.write("ui/pages/posts.lynpy", "from app.models.blog_post import BlogPost\n\ndef Posts():\n"
                                           "    return <Badge><p>{BlogPost.query().count()} posts</p></Badge>\n")
        self.assertEqual(self.lynpy("migrate:status", self.root).count("pending"), 5)
        self.assertEqual(self.lynpy("migrate", self.root).count("Migrated"), 5)
        self.assertIn("Nothing to migrate", self.lynpy("migrate", self.root))
        http = self.client()
        http.get("/admin/report-list").assert_ok().assert_see("ReportList")
        http.get("/posts").assert_ok().assert_see("0 posts").assert_see('class="badge"')
        self.assertEqual(self.lynpy("migrate:rollback", self.root, "--steps=1").count("Rolled back"), 5)
        self.assertIn("pending", self.lynpy("migrate:status", self.root))
        for wrong in ("../evil", "a b/c", "1x", "x/../../y"):
            with self.subTest(wrong):
                self.lynpy("make:page", wrong, self.root, code=1)
        self.assertIn("No database", self._without_database("migrate"))

    def _without_database(self, command: str) -> str:
        Db.reset()
        bare = os.path.join(os.path.dirname(self.root), "bare")
        self.lynpy("new", bare, "--minimal")
        # A project without lyn.json's "database" (and a bootstrap that connects none)
        cfg_file = os.path.join(bare, "lyn.json")
        with open(cfg_file, encoding="utf-8") as fh:
            cfg = json.load(fh)
        cfg.pop("database")
        with open(cfg_file, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh)
        return self.lynpy(command, bare, code=1)

    # --- make:crud ----------------------------------------------------------------

    FIELDS = "title:string,price:float,stock:int:nullable,notes:text:nullable,done:bool,state:enum(open|in review),due:date:nullable"

    def test_crud_functions_ask_for_sign_in_and_check_the_form(self) -> None:
        self.lynpy("new", self.root, "--saas")
        self.lynpy("migrate", self.root)
        self.assertIn("say what it holds", self.lynpy("make:crud", "Task", self.root, code=1))
        said = self.lynpy("make:crud", "Task", self.root, f"--fields={self.FIELDS}")
        self.assertIn("Whoever is signed in may open the page", said)
        self.assertIn("exists already", self.lynpy("make:crud", "Task", self.root, code=1))
        http = self.client()
        good = {"title": "Milk", "price": "1.5", "stock": "", "notes": "", "done": False, "state": "open", "due": ""}
        http.get("/tasks").assert_status(302)
        for fn, args in (("list_tasks", []), ("save_task", [None, good]), ("delete_task", [1])):
            http.rpc(fn, args).assert_status(401)
        http.acting_as({"id": 1})
        http.rpc("save_task", [None, {**good, "role": "admin", "id": 99}]).assert_ok().assert_json_path("result", 1)
        self.assertEqual(
            {k: v for k, v in Db.table("tasks").where("id", 1).first().items() if not k.endswith("_at")},
            {"id": 1, "title": "Milk", "price": 1.5, "stock": None, "notes": None, "done": 0, "state": "open", "due": None},
        )
        wrong = http.rpc("save_task", [None, {**good, "title": " ", "price": "x", "state": "gone", "stock": "1.5"}]).assert_status(422)
        self.assertEqual(sorted(wrong.json["data"]["errors"]), ["price", "state", "stock", "title"])
        for n in range(20):
            Db.table("tasks").insert({"title": f"Row {n:02}", "price": n, "done": 1, "state": "open"})
        found = http.rpc("list_tasks", ["Row", "title; DROP TABLE tasks", "asc", 99]).assert_ok().json["result"]
        self.assertEqual((found["total"], found["page"], found["pages"], len(found["items"])), (20, 2, 2, 5))
        http.rpc("delete_task", [1]).assert_ok()
        self.assertIsNone(Db.table("tasks").where("id", 1).first())

    @unittest.skipUnless(shutil.which("node"), "needs Node.js")
    def test_crud_page_in_a_browser(self) -> None:
        self.lynpy("new", self.root, "--saas")
        self.lynpy("migrate", self.root)
        self.lynpy("make:crud", "Task", self.root, f"--fields={self.FIELDS}")
        http = self.client()
        Auth.login({"id": 1})
        http.acting_as({"id": 1})
        with http.browser("/tasks") as page:
            page.assert_see("Nothing here yet.").click("New task")
            page.fill("[name=price]", "2").submit("form").assert_see("Title is required")
            page.fill("[name=title]", "Milk").check("[name=done]").select("[name=state]", "in review").submit("form")
            page.assert_see("1 in all, page 1 of 1").assert_text("table", "in review").assert_dont_see("Title *")
            page.click("button.edit").assert_see("Edit task #1")
            self.assertEqual(page.find("[name=title]").value, "Milk")
            page.fill("[name=title]", "Oat milk").submit("form").assert_text("table", "Oat milk")
            page.click("New task").fill("[name=title]", "Bread").fill("[name=price]", "3").submit("form")
            page.click("Title").assert_text("tbody tr", "Bread").click("button.sort", text="Title").assert_text("tbody tr", "Oat milk")
            page.fill("[type=search]", "brea").assert_see("1 in all").assert_dont_see("Oat milk")
            page.click("button.delete").assert_see("Really delete?").click("button.delete").assert_see("0 in all")
            page.assert_no_errors()
        self.assertEqual([r["title"] for r in Db.table("tasks").get()], ["Oat milk"])

    def test_crud_from_a_table_leaves_out_secrets_and_roles(self) -> None:
        self.lynpy("new", self.root, "--saas")
        self.lynpy("migrate", self.root)
        said = self.lynpy("make:crud", "User", self.root, "--ability=users")
        self.assertIn("password_hash, role", said)
        page = self.read("ui/pages/users.lynpy")
        note = [line for line in page.splitlines() if "password_hash" in line]
        self.assertEqual(note, ["    # The table wants these in a new row too, and the page leaves them out. Fill them in here: password_hash"])
        self.assertEqual(page.count('@auth("users")'), 4)
        http = self.client()
        http.acting_as({"id": 1, "role": "member"}).rpc("list_users", []).assert_status(403)
        Db.table("users").insert({"name": "Ann", "email": "ann@x.example", "password_hash": "hash-of-ann", "role": "boss"})
        listed = http.acting_as({"id": 1, "role": "admin"}).rpc("list_users", []).assert_ok()
        self.assertIn("ann@x.example", listed.body)
        shown = http.acting_as({"id": 1, "role": "admin"}).get("/users").body
        self.assertIn("ann@x.example", shown)
        for kept in ("hash-of-ann", "boss"):
            self.assertNotIn(kept, listed.body)
            self.assertNotIn(kept, shown)
        # What the page doesn't show, it doesn't save either
        ann = Db.table("users").where("email", "ann@x.example").first()["id"]
        values = {"name": "Ann", "email": "ann@x.example", "role": "admin", "password_hash": "x"}
        http.acting_as({"id": 1, "role": "admin"}).rpc("save_user", [ann, values]).assert_ok()
        row = Db.table("users").where("id", ann).first()
        self.assertEqual((row["role"], row["password_hash"]), ("boss", "hash-of-ann"))
        self.assertIn("no column nope", self.lynpy("make:crud", "User", self.root, "--force", "--fields=nope", code=1))
        self.assertIn("exclude", self.lynpy("make:crud", "User", self.root, "--public", "--ability=x", code=1))
        self.assertNotIn("@auth", (self.lynpy("make:crud", "User", self.root, "--public", "--force"), self.read("ui/pages/users.lynpy"))[1])

    FAR = "CREATE TABLE \"order\" (id INTEGER PRIMARY KEY, name TEXT, stamp INTEGER, amount NUMERIC)"
    FAR_ROWS = """INSERT INTO "order" VALUES (9007199254740992, 'even', 5, 1.5), (7, 'small', -9007199254740991, 2),
        (9007199254740993, 'odd', 9223372036854775807, 9007199254740995), (-3, 'below', NULL, NULL)"""

    def test_crud_keeps_every_whole_number(self) -> None:
        self.lynpy("new", self.root, "--saas")
        self.lynpy("migrate", self.root)
        Db.connection().execute(self.FAR)
        Db.connection().execute(self.FAR_ROWS)
        self.lynpy("make:crud", "order", self.root)
        self.lynpy("make:crud", "order", self.root, "--force")
        http = self.client().acting_as({"id": 1})
        shown = http.get("/order").assert_ok().body
        self.assertIn("9007199254740993", shown)
        self.assertIsNone(re.search(r"[:\[,] ?900719925474099[235][^0-9<\"&]", shown))
        listed = http.rpc("list_order", ["", "id", "asc", 1]).assert_ok().json["result"]["items"]
        odd = {"id": "9007199254740993", "name": "odd", "stamp": "9223372036854775807", "amount": "9007199254740995"}
        self.assertEqual(listed, [
            {"id": -3, "name": "below", "stamp": None, "amount": None},
            {"id": 7, "name": "small", "stamp": -9007199254740991, "amount": 2},
            {"id": "9007199254740992", "name": "even", "stamp": 5, "amount": 1.5}, odd,
        ])
        values = {k: v for k, v in odd.items() if k != "id"}
        before = Db.connection().query('SELECT * FROM "order" ORDER BY id')
        http.rpc("save_order", [odd["id"], values]).assert_ok().assert_json_path("result", odd["id"])
        self.assertEqual(Db.connection().query('SELECT * FROM "order" ORDER BY id'), before)
        http.rpc("save_order", [odd["id"], {**values, "name": "changed"}]).assert_ok()
        http.rpc("save_order", [-3, {**values, "name": "below 0"}]).assert_ok()
        self.assertEqual([r["name"] for r in Db.connection().query('SELECT name FROM "order" ORDER BY id')], ["below 0", "small", "even", "changed"])
        http.rpc("delete_order", [odd["id"]]).assert_ok()
        self.assertEqual([r["id"] for r in Db.connection().query('SELECT id FROM "order" ORDER BY id')], [-3, 7, 9007199254740992])

        # "Saved" and "deleted" only when a row was
        http.rpc("delete_order", [7]).assert_ok()
        for fn, args, why in (
            ("delete_order", [7], "Not deleted: there is no #7 any more, or the database keeps it"),
            ("save_order", [7, values], "Not saved: there is no #7 any more"),
        ):
            self.assertEqual(http.rpc(fn, args).assert_status(409).json["error"], why)
        for event, row in (("INSERT", "NEW"), ("UPDATE", "NEW"), ("DELETE", "OLD")):
            Db.connection().execute(
                f'CREATE TRIGGER keep_{event} BEFORE {event} ON "order" WHEN {row}.name IN (\'skip\', \'even\') '
                "BEGIN SELECT RAISE(IGNORE); END"
            )
        skip = {**values, "name": "skip"}
        for fn, args, why in (
            ("save_order", [None, skip], "Not saved: the database didn't take the new row"),
            ("save_order", [-3, skip], "Not saved: the database left #-3 as it was"),
            ("delete_order", ["9007199254740992"], "Not deleted"),
        ):
            self.assertIn(why, http.rpc(fn, args).assert_status(409).json["error"])
        self.assertEqual(len(Db.connection().query('SELECT id FROM "order"')), 2)

    @unittest.skipUnless(shutil.which("node"), "needs Node.js")
    def test_crud_of_long_ids_in_a_browser(self) -> None:
        self.lynpy("new", self.root, "--saas")
        self.lynpy("migrate", self.root)
        for more in ([], ["--virtual"]):
            Db.connection().execute('DROP TABLE IF EXISTS "order"')
            Db.connection().execute(self.FAR)
            Db.connection().execute(self.FAR_ROWS)
            self.lynpy("make:crud", "order", self.root, "--force", *more)
            before = Db.connection().query('SELECT * FROM "order" ORDER BY id')
            http = self.client()
            Auth.login({"id": 1})
            http.acting_as({"id": 1})
            with self.subTest(more), http.browser("/order") as page:  # the longest id comes first
                page.click("button.edit").assert_see("Edit order #9007199254740993").submit("form").assert_dont_see("Edit order")
                self.assertEqual(Db.connection().query('SELECT * FROM "order" ORDER BY id'), before)
                page.click("button.delete").click("button.delete").assert_see("3 in all")
                self.assertEqual([r["id"] for r in Db.connection().query('SELECT id FROM "order" ORDER BY id')], [-3, 7, 9007199254740992])
                Db.connection().execute('DELETE FROM "order" WHERE id = 9007199254740992')
                page.click("button.delete").click("button.delete").assert_see("Not deleted: there is no #9007199254740992 any more")
                page.assert_no_errors()

    def test_names_can_not_put_code_in_the_page(self) -> None:
        for spec in ("a b", 'x"+y', "x:string:maybe", "x:blob", "x:enum", 'x:enum(a"|b)', "x:enum(<b>)", "id", "x,x", "x:string:nullable:y"):
            with self.subTest(spec), self.assertRaises(ScaffoldError):
                parse_fields(spec)
        for model in ("task", "Task()", "Ta sk", "../X", ""):
            with self.subTest(model), self.assertRaises(ScaffoldError):
                Crud(model)
        page = crud_page(Crud("Category", [Field("done", "boolean", False)]), "")
        self.assertIn("def list_categories(", page)
        self.assertNotIn("__", page)
        self.assertNotIn('type="search"', page)

    # --- queue, schedule, build, split:plan -------------------------------------------

    def test_queue_and_schedule_commands(self) -> None:
        self.lynpy("new", self.root, "--saas")
        with open(os.path.join(self.root, "app", "bootstrap.py"), "a", encoding="utf-8") as fh:
            fh.write(
                "from lyn import Schedule\n"
                "def ship(payload, job):\n    if payload == 'bad':\n        raise ValueError('lost')\n"
                "Queue.define('ship', ship, max_attempts=1)\n"
                "Schedule.daily_at('report', '03:00', lambda: None)\n"
            )
        self.lynpy("queue:status", self.root)
        bad = Queue.dispatch("ship", "bad")
        Queue.dispatch("ship", "good")
        self.assertIn("Processed 2", self.lynpy("queue:work", "--once", self.root))
        self.assertIn("completed: 1  failed: 1", self.lynpy("queue:status", self.root))
        self.assertEqual(json.loads(self.lynpy("queue:status", "--json", self.root))["failed"], 1)
        self.assertIn(bad, self.lynpy("queue:failed", self.root))
        self.assertIn("Not a failed job", self.lynpy("queue:retry", "nope", self.root, code=1))
        self.assertIn("Queued again: 1", self.lynpy("queue:retry", bad, self.root))
        self.lynpy("queue:work", "--once", self.root)
        self.assertIn("Queued again: 1", self.lynpy("queue:retry", "--all", self.root))
        self.assertRegex(self.lynpy("schedule:list", self.root), r"report\s+0 3 \* \* \*\s+next \d{4}-\d\d-\d\d 03:00")

    @unittest.skipUnless(os.name == "posix", "needs POSIX signals")
    def test_a_worker_finishes_its_job_when_told_to_stop(self) -> None:
        self.lynpy("new", self.root, "--saas")
        with open(os.path.join(self.root, "app", "bootstrap.py"), "a", encoding="utf-8") as fh:
            fh.write(
                "import time\n"
                "def slow(payload, job):\n    print('begun', flush=True)\n    time.sleep(0.6)\n"
                f"    open({os.path.join(self.root, 'done.txt')!r}, 'w').close()\n"
                "Queue.define('slow', slow)\n"
            )
        self.lynpy("queue:status", self.root)
        Queue.dispatch("slow")
        Queue.dispatch("slow", None, delay=3600)
        worker = subprocess.Popen(
            [sys.executable, "-m", "lyn", "queue:work", self.root], stdout=subprocess.PIPE, text=True,
            env={**os.environ, "PYTHONPATH": PACKAGE_ROOT},
        )
        self.addCleanup(worker.stdout.close)  # type: ignore[union-attr]
        self.addCleanup(worker.wait)
        self.addCleanup(worker.kill)
        for line in worker.stdout:  # type: ignore[union-attr]
            if line.startswith("begun"):
                break
        worker.send_signal(signal.SIGTERM)
        self.assertEqual(worker.wait(timeout=10), 0)
        self.assertTrue(os.path.exists(os.path.join(self.root, "done.txt")))
        self.assertEqual((Queue.stats()["completed"], Queue.stats()["queued"]), (1, 1))

    def test_build_checks_the_app_and_writes_the_entry_files(self) -> None:
        self.lynpy("new", self.root)
        # lynpy new wrote a random APP_KEY in .env: nothing to warn about
        self.assertNotIn("Set APP_KEY", self.lynpy("build", self.root))
        self.assertTrue(os.listdir(os.path.join(self.root, ".lyn-cache", "compiled")))
        space: dict[str, object] = {"__file__": os.path.join(self.root, "wsgi.py")}
        exec(compile(self.read("wsgi.py"), "wsgi.py", "exec"), space)
        status: list[str] = []
        body = space["application"](  # type: ignore[operator]
            {"REQUEST_METHOD": "GET", "PATH_INFO": "/about", "wsgi.input": io.BytesIO()}, lambda s, h: status.append(s)
        )
        self.assertIn(b"Zero-JS", b"".join(body))
        self.assertEqual(status, ["200 OK"])
        self.write("wsgi.py", "# mine\n")
        self.write("ui/pages/broken.lynpy", "def Broken():\n    return <p>\n")
        self.assertIn("broken.lynpy:2", self.lynpy("build", self.root, code=1))
        self.assertEqual(self.read("wsgi.py"), "# mine\n")

    def test_split_plan(self) -> None:
        self.write("ui/pages/index.lynpy", '@service("billing")\ndef charge(cents: int):\n    return cents\n\n'
                                           '@service("billing")\ndef refund(cents: int):\n    return cents\n\n'
                                           "def Index():\n    def go():\n        charge(1)\n    return <button onClick={go}>Pay</button>\n")
        plan = self.lynpy("split:plan", self.root)
        self.assertRegex(plan, r"billing\n  charge\s+browser and other nodes\n  refund\s+other nodes only")
        self.assertEqual(json.loads(self.lynpy("split:plan", "--json", self.root)), {"services": {"billing": ["charge", "refund"]}})


if __name__ == "__main__":
    unittest.main()
