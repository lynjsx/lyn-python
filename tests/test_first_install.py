"""Somebody's first app: what `lynpy new` prints works when it is copied, in every starter, and the commands say what they do."""

from __future__ import annotations

import contextlib
import io
import json
import logging
import os
import re
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import time
import unittest
import urllib.request
from datetime import datetime, timezone
from unittest.mock import patch

from devtools_base import DevtoolsCase
from lyn import App, AppTester, Auth, Db
from lyn.cli import Cli
from lyn.config import Config
from lyn.env import Env
from lyn.migrations import Migrator, new_stamp, next_stamp
from lyn.scaffold import generate_crud
from lyn.starters import PRESETS

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LYNPY = os.path.join(REPO, "bin", "lynpy")
NODE = shutil.which("node")


class FirstInstallCase(DevtoolsCase):
    def setUp(self) -> None:
        super().setUp()
        self.addCleanup(lambda path: sys.path.__setitem__(slice(None), path), list(sys.path))
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for name in ("APP_NAME", "APP_ENV", "LYN_ENV", "APP_KEY"):
            os.environ.pop(name, None)  # what another test's .env left behind
        self.addCleanup(Env.built, False)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.root)

    def lynpy(self, *args: str, code: int = 0) -> str:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            got = Cli.run(list(args))
        self.assertEqual(got, code, out.getvalue())
        return out.getvalue()

    def shell(self, script: str, code: int = 0, **env: str) -> str:
        """Runs a script as a person's shell does, from self.root, with this repository's lynpy not on the PATH."""
        clean = {k: v for k, v in os.environ.items() if k not in ("LYN_ENV", "APP_ENV", "APP_KEY", "APP_NAME", "DB_DATABASE", "LYN_APP_SECRET")}
        out = subprocess.run(["sh", "-ec", script], cwd=self.root, capture_output=True, text=True, timeout=120, env={**clean, **env})
        self.assertEqual(out.returncode, code, out.stdout + out.stderr)
        return out.stdout + out.stderr

    def new(self, name: str = "my-app", *options: str) -> str:
        """An app with its migrations run; its folder."""
        self.lynpy("new", name, *options)
        root = os.path.join(self.root, name)
        if "--minimal" not in options:
            self.lynpy("migrate", root)
        return root

    def client(self, root: str, hot: bool = True) -> AppTester:
        return AppTester(App.from_config(root, hot=hot))

    def sign_up(self, http: AppTester, email: str = "ada@example.com") -> None:
        res = http.post("/register", {"name": "Ada", "email": email, "password": "correct horse"})
        self.assertEqual((res.status, res.header("location")), (302, "/dashboard"))

    def rpc(self, http: AppTester, fn: str, *args: object) -> tuple[int, dict]:
        res = http.post_json("/_lyn/rpc", {"fn": fn, "args": list(args)}, headers={"X-Lyn-Rpc": "1"})
        return res.status, res.json

    def files(self, root: str) -> set[str]:
        return {os.path.relpath(os.path.join(d, f), root) for d, _, names in os.walk(root) for f in names}


class NewTest(FirstInstallCase):
    def test_the_printed_steps_run_as_they_are(self) -> None:
        for preset in PRESETS:
            with self.subTest(preset):
                name = f"my {preset}'s app"
                said = self.shell(f"{shlex.quote(sys.executable)} {shlex.quote(LYNPY)} new {shlex.quote(name)} --{preset}")
                steps = [line.strip() for line in said.split("Next steps:\n")[1].splitlines() if line.startswith("  ")]
                self.assertEqual(steps[0], f"cd {shlex.quote(name)}")
                self.assertEqual(any(step.endswith(" migrate") for step in steps), preset != "minimal")
                at = next(i for i, step in enumerate(steps) if step.endswith(" serve"))
                self.assertIn("http://127.0.0.1:8080", steps[at + 1])
                self.assertIn("/_lyn/studio", steps[at + 2])
                # What it prints before serve, and then the server on a free port
                self.shell("\n".join(steps[:at]) + f"\n{steps[at].removesuffix(' serve')} check")
                self._serves("\n".join([*steps[:at], f"exec {steps[at]}"]), "/api/health" if preset == "api" else "/")

    def _serves(self, script: str, path: str) -> None:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        env = {k: v for k, v in os.environ.items() if k not in ("LYN_ENV", "APP_ENV")}
        log = os.path.join(self.folder(), "log")
        with open(log, "w", encoding="utf-8") as out:
            server = subprocess.Popen(["sh", "-ec", f"{script} --port={port}"], cwd=self.root, stdout=out, stderr=out, env=env)
        try:
            for _ in range(150):
                # The address is in the file at once: a container's log shows it
                if f"http://127.0.0.1:{port}" in self.read(log) or server.poll() is not None:
                    break
                time.sleep(0.1)
            self.assertIn(f"listening on http://127.0.0.1:{port}", self.read(log))
            with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=20) as res:
                self.assertEqual(res.status, 200)
        finally:
            server.send_signal(signal.SIGTERM)
            server.wait(20)

    def test_the_name_of_the_command(self) -> None:
        """Plain `lynpy` where the shell finds this program by it, its path elsewhere, also through a link."""
        folder = self.folder()
        os.symlink(LYNPY, os.path.join(folder, "lynpy"))
        path = os.pathsep.join([folder, os.path.dirname(sys.executable), os.environ["PATH"]])
        self.assertIn("\n  lynpy serve\n", self.shell("lynpy new one --minimal", PATH=path))
        # (another lynpy is first on the PATH)
        other = self.folder()
        self.write("lynpy", "#!/bin/sh\nexit 3\n", other)
        os.chmod(os.path.join(other, "lynpy"), 0o755)
        self.assertIn(f"\n  {folder}/lynpy serve\n", self.shell(f"{folder}/lynpy new two --minimal", PATH=f"{other}{os.pathsep}{path}"))
        said = self.shell(f"{shlex.quote(sys.executable)} -m lyn new three --minimal", PYTHONPATH=REPO)
        self.assertIn(f"\n  {shlex.quote(sys.executable)} -m lyn serve\n", said)

    def test_a_folder_with_files_is_refused(self) -> None:
        self.write("site/notes.txt", "mine")
        self.assertIn("holds files already (notes.txt)", self.lynpy("new", "site", code=1))
        self.assertEqual(self.files(os.path.join(self.root, "site")), {"notes.txt"})
        for name in ("empty", "repo/.git"):
            os.makedirs(name)
        self.assertNotIn("  cd", self.shell(f"cd empty && {shlex.quote(sys.executable)} {shlex.quote(LYNPY)} new . --minimal"))
        self.lynpy("new", "repo", "--minimal")
        self.assertIn("One", self.read(os.path.join(self.new("one", "--minimal"), "lyn.json")))
        self.assertIn("Unknown preset", self.lynpy("new", "x", "--preset=nope", code=1))
        self.assertIn("no option --fast", self.lynpy("new", "x", "--fast", code=1))
        self.assertIn("Usage", self.lynpy("new", "x", "--api", "--saas", code=1))
        self.assertFalse(os.path.exists("x"))

    def test_env_and_gitignore(self) -> None:
        before = os.umask(0)
        self.addCleanup(os.umask, before)
        modes: list[int] = []
        real = os.open

        def watched(path: str, flags: int, mode: int = 0o777, **more: object) -> int:
            if str(path).endswith(".env"):
                modes.append(mode)
            return real(path, flags, mode, **more)  # type: ignore[arg-type]

        with patch.object(os, "open", watched):
            root = self.new("app")
        self.assertEqual((modes, stat.S_IMODE(os.stat(f"{root}/.env").st_mode)), ([0o600], 0o600))
        self.lynpy("build", root)
        self.lynpy("ui:export", f"{root}/ui/components/Counter.lynpy", f"--out={root}/dist/ui/Counter.lyn-ui.json")
        subprocess.run(["git", "init", "-q", root], check=True)
        out = subprocess.run(["git", "-C", root, "status", "--porcelain", "-uall"], capture_output=True, text=True, check=True).stdout
        self.assertNotRegex(out, r"\.env|\.lyn-cache|sqlite|dist/|__pycache__")
        self.assertIn("ui/pages/index.lynpy", out)


class StartersTest(FirstInstallCase):
    def test_signing_up_in_and_out(self) -> None:
        for preset in ("default", "saas"):
            with self.subTest(preset):
                Db.reset()
                root = self.new(preset, f"--{preset}")
                http = self.client(root)
                for page in ("/", "/about", "/register", "/login"):
                    http.get(page).assert_ok()
                self.assertEqual(http.get("/dashboard").assert_status(302).header("location"), "/login")
                bad = {"name": "Ada", "email": "ada@example.com", "password": "short"}
                for wrong in (bad, {**bad, "password": "correct horse", "email": "ada"}, {**bad, "password": "correct horse", "name": " "}, {}):
                    self.assertEqual(http.post("/register", wrong).header("location"), "/register?error=invalid")
                http.get("/register?error=invalid").assert_see("8 characters or more")
                self.assertEqual(Db.table("users").count(), 0)  # nobody has an account that they didn't make
                self.sign_up(http, " Ada@Example.com ")
                http.get("/dashboard").assert_ok().assert_see("Hello, Ada").assert_see("ada@example.com").assert_see("member")
                row = Db.table("users").first()
                self.assertTrue(row["password_hash"].startswith("pbkdf2$600000$"))
                self.assertEqual(http.post("/register", {**bad, "password": "correct horse"}).header("location"), "/register?error=taken")
                http.post("/logout").assert_status(302)
                self.assertEqual(http.get("/dashboard").assert_status(302).header("location"), "/login")
                form = {"email": "ADA@example.com", "password": "correct horse"}
                self.assertEqual(http.post("/login", {**form, "password": "wrong horse"}).header("location"), "/login?error=1")
                http.get("/login?error=1").assert_see("Wrong e-mail address or password")
                self.assertEqual(http.post("/login", form).header("location"), "/dashboard")
                http.get("/dashboard").assert_ok()
                self.assertEqual([http.post("/login", {}).status for _ in range(12)][-1], 429)
                self.assertEqual([http.post("/register", {}).status for _ in range(12)][-1], 429)

    def test_an_answer_takes_as_long_with_and_without_an_account(self) -> None:
        http = self.client(self.new())
        self.sign_up(http)
        hashed: list[str] = []
        real = Auth.hash_password.__func__

        def counted(cls: type[Auth], password: str, **more: object) -> str:
            hashed.append(password)
            return real(cls, password, iterations=1000)

        checked: list[str] = []
        verify = Auth.verify_password.__func__

        def verified(cls: type[Auth], password: str, stored: str) -> bool:
            checked.append(stored)
            return verify(cls, password, stored)

        Auth._dummy_hash = Auth.hash_password("x")
        with patch.object(Auth, "hash_password", classmethod(counted)), patch.object(Auth, "verify_password", classmethod(verified)):
            for email in ("ada@example.com", "bob@example.com"):
                http.post("/register", {"name": "x", "email": email, "password": "correct horse"}).assert_status(302)
            self.assertEqual(hashed, ["correct horse"] * 2)
            for email in ("ada@example.com", "nobody@example.com"):
                http.post("/login", {"email": email, "password": "wrong horse"}).assert_status(302)
        self.assertEqual([s.split("$")[1] for s in checked], ["600000", "600000"])

    def test_projects_are_their_owners(self) -> None:
        root = self.new("shop", "--saas")
        http = self.client(root)
        for page in ("/projects", "/settings"):
            self.assertEqual(http.get(page).assert_status(302).header("location"), "/login")
        for call in (("add_project", "x", "free"), ("delete_project", 1), ("save_name", "x")):
            self.assertEqual(self.rpc(http, *call)[0], 401, call)
        self.assertNotEqual(self.rpc(http, "my_projects")[0], 200)
        self.assertEqual(http.get("/auth/login").header("location"), "/login")
        self.assertEqual(http.get("/auth/signup").header("location"), "/register")

        self.sign_up(http)
        status, out = self.rpc(http, "add_project", " Moon ", "pro")
        self.assertEqual((status, [(p["name"], p["plan"]) for p in out["result"]]), (200, [("Moon", "pro")]))
        for wrong in (("", "pro"), ("x", "gold"), ("x" * 101, "free")):
            self.assertEqual(self.rpc(http, "add_project", *wrong)[0], 422, wrong)
        http.get("/projects").assert_see("Moon")

        bob = self.client(root)
        self.sign_up(bob, "bob@example.com")
        bob.get("/projects").assert_ok().assert_dont_see("Moon")
        self.assertEqual(self.rpc(bob, "delete_project", 1), (200, {"ok": True, "result": []}))
        http.get("/projects").assert_see("Moon")
        self.assertEqual(self.rpc(http, "save_name", " Ada L. ")[1]["result"], "Ada L.")
        self.assertEqual([u["name"] for u in Db.table("users").order_by("id").get()], ["Ada L.", "Ada"])
        self.assertEqual(self.rpc(http, "delete_project", 1)[1]["result"], [])

    @unittest.skipUnless(NODE, "needs Node.js")
    def test_the_pages_in_a_browser(self) -> None:
        http = self.client(self.new("shop", "--saas"))
        self.sign_up(http)
        with http.browser("/projects") as page:
            page.fill("input", "Moon").select("select", "pro").click("button", text="Add project")
            page.assert_text("li", "Moon (pro)").click("button", text="Delete").assert_dont_see("Moon (pro)")
            page.fill("input", " ").click("button", text="Add project").assert_text(".error", "name")
            page.visit("/settings").fill("input", "Ada L.").click("button", text="Save").assert_see("Saved.")
            page.visit("/dashboard").assert_see("Hello, Ada L.").assert_no_errors()
        with http.browser("/") as page:
            page.click("button", text="Increment").assert_see("Clicked 1 times").click("button", text="Call Python Server")
            page.assert_see("Hello Python Dev from Python").assert_no_errors()

    def test_the_json_starter(self) -> None:
        http = self.client(self.new("my-api", "--api"))
        self.assertTrue(http.get("/api/health").assert_ok().json["ok"])
        http.get("/api/echo/7?q=x").assert_ok().assert_json_path("id", 7).assert_json_path("q", "x")
        self.assertEqual(http.get("/api/items").json, {"items": []})
        self.assertEqual(http.post_json("/api/items", {"title": "Moon"}).assert_status(201).json, {"id": 1, "title": "Moon"})
        http.post_json("/api/items", {"title": "x"}).assert_status(422)
        http.post_json("/api/items", {}).assert_status(422)
        self.assertEqual(http.get("/api/items").json, {"items": [{"id": 1, "title": "Moon"}]})
        self.assertEqual(http._dispatch("DELETE", "/api/items/1").json, {"deleted": 1})

    def test_titles(self) -> None:
        root = self.new("my-shop", "--minimal")
        self.write("ui/pages/plain.lynpy", "def Plain():\n    return <p>x</p>\n", root)
        http = self.client(root)
        for path, title in (("/", "My Shop"), ("/plain", "My Shop"), ("/about", "About")):
            http.get(path).assert_see(f"<title>{title}</title>")
        http.get("/").assert_see("<h1>My Shop</h1>")
        self.write("lyn.json", json.dumps({}), root)
        self.assertEqual(Config.load_file(root).title, "My Shop")  # .env's APP_NAME
        os.environ.pop("APP_NAME")
        self.assertEqual(Config.load_file(root).title, "my-shop")

    @unittest.skipUnless(NODE, "needs Node.js")
    def test_the_first_page_of_the_guide_and_of_the_readme(self) -> None:
        for file in ("README.md", "docs/getting-started.md"):
            for preset in ("default", "minimal"):
                with self.subTest(file, preset=preset):
                    os.chdir(self.root)
                    self.reset()
                    text = self.read(os.path.join(REPO, file))
                    found = re.search(r"```bash\n(lynpy make:crud Note [^\n]*)\n```.*?```python\n(# ui/pages/index\.lynpy\n.*?)```", text, re.DOTALL)
                    assert found is not None
                    root = self.new(f"{file[:4]}-{preset}", f"--{preset}")
                    os.chdir(root)
                    self.lynpy(*shlex.split(found[1])[1:])
                    self.write("ui/pages/index.lynpy", found[2], root)
                    self.lynpy("check")
                    http = self.client(root)
                    with http.browser("/") as page:
                        page.assert_title("Notes (0)").fill("input", "Milk").click("button", text="Add")
                        page.assert_text("li", "Milk").assert_title("Notes (1)").assert_no_errors()
                    http.get("/").assert_see("Milk")

    def test_the_steps_in_the_guides(self) -> None:
        """The same in the README, in the guide and in what `new` prints."""
        steps = "lynpy new my-app\ncd my-app\nlynpy migrate\nlynpy serve\n"
        for file in ("README.md", "docs/getting-started.md"):
            text = self.read(os.path.join(REPO, file))
            self.assertIn(f"```bash\n{steps}```", text, file)
            self.assertLess(text.index("sudo apt install python3 python3-venv git"), text.index(". .venv/bin/activate"))
            self.assertLess(text.index(". .venv/bin/activate"), text.index("lynpy new my-app"))
        said = [line.strip() for line in self.lynpy("new", "my-app").split("Next steps:\n")[1].splitlines()[:3]]
        self.assertEqual("\n".join(["lynpy new my-app", *said, ""]), steps)


class CrudTest(FirstInstallCase):
    def test_the_page_works_and_says_who_may_open_it(self) -> None:
        root = self.new()
        os.chdir(root)
        said = self.lynpy("make:crud", "Product", "--fields=name:string,price:float")
        self.assertRegex(said, r"Created \S+_create_products\.py, and the table products")
        self.assertIn("Open http://127.0.0.1:8080/products", said)
        self.assertIn("Whoever is signed in may open the page and change its rows: sign up at http://127.0.0.1:8080/register.", said)
        self.assertNotIn(" migrate\n", said)
        self.lynpy("make:crud", "Product", "--auth", "--force")
        http = self.client(root)
        self.assertEqual(http.get("/products").assert_status(302).header("location"), "/login")
        self.assertEqual(self.rpc(http, "save_product", None, {"name": "Tea", "price": "3.5"})[0], 401)
        self.sign_up(http)
        self.assertEqual(self.rpc(http, "save_product", None, {"name": "Tea", "price": "3.5"}), (200, {"ok": True, "result": 1}))
        http.get("/products").assert_ok().assert_see("Tea")

        said = self.lynpy("make:crud", "Product", "--public", "--force")
        self.assertIn("Everybody may open the page and change its rows", said)
        self.client(root).get("/products").assert_ok()

    def test_migrations_that_wait_are_named(self) -> None:
        self.lynpy("new", "shop")
        said = self.lynpy("make:crud", "Product", "shop", "--fields=name:string")
        self.assertRegex(said, r"Next steps:\n  \S+ migrate\n  \S+ serve\n")
        self.assertIn("create_users", self.lynpy("migrate", "shop"))

    def test_the_accounts_are_for_admins(self) -> None:
        root = self.new()
        os.chdir(root)
        said = self.lynpy("make:crud", "User")
        self.assertIn("Only an account with the role admin may open the page: sign up at http://127.0.0.1:8080/register", said)
        http = self.client(root)
        self.assertEqual(http.get("/users").assert_status(302).header("location"), "/login")
        self.sign_up(http)
        http.get("/users").assert_status(403)
        self.assertEqual(self.rpc(http, "list_users")[0], 403)
        if sys.version_info >= (3, 12) or shutil.which("sqlite3"):
            way = said.split("give your account the role:\n")[1].strip().replace("you@example.com", "ada@example.com")
            subprocess.run(way, shell=True, cwd=root, check=True, capture_output=True)
            http.get("/users").assert_ok().assert_see("ada@example.com").assert_dont_see("pbkdf2")
        self.assertIn("Everybody", self.lynpy("make:crud", "users", "--public", "--force"))

    def test_an_ability_and_apps_without_a_sign_in(self) -> None:
        root = self.new()
        said = self.lynpy("make:crud", "Tag", root, "--fields=name:string", "--ability=tags")
        self.assertIn("the permission tags, or with the role admin", said)
        self.assertIn("exclude", self.lynpy("make:crud", "Tag", root, "--auth", "--public", code=1))
        # Another users table, and a sign-in without a sign-up
        Db.connection().execute("ALTER TABLE users RENAME COLUMN role TO job")
        os.unlink(f"{root}/ui/pages/register.lynpy")
        said = self.lynpy("make:crud", "Tag", root, "--ability=tags", "--force")
        self.assertIn("sign in at http://127.0.0.1:8080/login, and give your account the permission tags at", said)
        self.assertIn("(in the app's database)", self._how_with_another_database(root))

        Db.reset()
        bare = self.new("bare", "--minimal")
        said = self.lynpy("make:crud", "Tag", bare, "--fields=name:string")
        self.assertIn("this app has no sign-in: there is no page at /login", said)
        self.assertIn("--public --force", said)

    def _how_with_another_database(self, root: str) -> str:
        project = App.from_config(root).project
        Db.connect(":memory:")
        Db.schema().create("users", lambda t: (t.id(), t.string("email"), t.string("role")))
        return Cli._who_may_open(project, '@auth("admin")', "users", "http://x")

    def test_wrong_fields_write_nothing(self) -> None:
        root = self.new()
        before = self.files(root)
        for args in (["--fields=price:money"], ["--fields=name:string:maybe"], ["--fields=name:string", "--fast"], ["--fields=name:string", "extra", "more"], []):
            self.lynpy("make:crud", "Thing", root, *args, code=1)
        self.assertEqual({f for f in self.files(root) - before if "__pycache__" not in f}, set())

    def test_studio_keeps_the_accounts_for_admins(self) -> None:
        root = self.new()
        project = App.from_config(root, hot=True).project
        made = generate_crud(project, "users", guard="", accounts_open=False)
        self.assertEqual(made["guard"], '@auth("admin")')
        from devtools_base import Studio

        st = Studio(App.from_config(root, hot=True))
        for given, mode in (
            ({"model": "users", "auth": False, "force": True}, "Paginated DataTable, for admins"),
            ({"model": "Tag", "fields": "name:string", "auth": True}, "Paginated DataTable, for signed-in people; database/migrations/"),
            ({"model": "Tag", "auth": False, "force": True, "virtual": True}, "VirtualList, open to everybody"),
        ):
            status, out = st.post("ui/crud", given)
            self.assertEqual((status, set(out)), (200, {"ok", "path", "component", "table", "route", "mode"}), out)
            self.assertTrue(out["mode"].startswith(mode), out["mode"])


class MigrationsTest(FirstInstallCase):
    def test_they_run_in_the_order_they_were_made(self) -> None:
        root = self.new("shop", "--minimal")
        for name in ("create_notes", "add_color_to_notes", "a_third"):
            self.lynpy("make:migration", name, root)
        made = [m.name for m in Migrator.files(f"{root}/database/migrations")]
        self.assertEqual([m[18:] for m in made], ["create_notes", "add_color_to_notes", "a_third"])
        self.assertRegex(made[0], r"^\d{4}_\d\d_\d\d_\d{6}_create_notes$")

    def test_the_next_name(self) -> None:
        now = datetime(2026, 12, 24, 23, 59, 59, tzinfo=timezone.utc)
        for there, expected in (
            ([], "2026_12_24_235959"),
            (["2026_12_24_235958_a.py", "notes.txt", "001_old.sql"], "2026_12_24_235959"),
            (["2026_12_24_235959_a.py"], "2026_12_25_000000"),
            (["20261224235959_a.py"], "2026_12_24_235959"),  # (sorts after it)
            (["20270101000000_a.py"], "2027_01_01_000001"),
            (["2026_12_31_235959_a.sql", "20261224000000_b.py"], "2027_01_01_000000"),
        ):
            with self.subTest(there):
                folder = self.folder()
                for name in there:
                    self.write(name, "", folder)
                stamp = new_stamp(folder, now)
                self.assertEqual(stamp, expected)
                self.assertGreater(f"{stamp}_z", max((n for n in there if n[0].isdigit()), default=""))
        self.assertEqual(new_stamp(os.path.join(self.root, "none"), now), "2026_12_24_235959")
        self.assertGreater(next_stamp("2026_99_99_000000"), "2026")

    def test_an_app_that_migrates_when_it_is_served(self) -> None:
        for how, calls in {"the folder": "Db.Migrator().run_dir(folder)", "a list": 'Db.Migrator().run([("001_notes", "CREATE TABLE notes (id INTEGER)")])'}.items():
            with self.subTest(how):
                Db.reset()
                root = os.path.join(self.root, how.replace(" ", "-"))
                self.lynpy("new", root, "--minimal")
                self.lynpy("make:migration", "create_posts", root)
                with open(f"{root}/app/bootstrap.py", "a", encoding="utf-8") as fh:
                    fh.write(f'\nfrom lyn import Db\n\nDb.connect(os.path.join(root, "database/app.sqlite"))\nfolder = os.path.join(root, "database/migrations")\n{calls}\n')
                self.assertRegex(self.lynpy("migrate:status", root), r"^pending +\S+_create_posts\n$")
                self.assertRegex(self.lynpy("migrate", root), r"^Migrated: \S+_create_posts\n$")
                self.assertRegex(self.lynpy("migrate:rollback", root), r"^Rolled back: \S+_create_posts\n$")
                Db.reset()
                App.from_config(root)  # served: now they run
                self.assertTrue(Db.has_table("posts" if how == "the folder" else "notes"))

    def test_no_command_leaves_a_connection_open(self) -> None:
        """Python 3.13 says so of each one, in the middle of what the command prints."""
        root = self.new("shop", "--api")
        lynpy = f"{shlex.quote(sys.executable)} -W always {shlex.quote(LYNPY)}"
        for command in ("migrate", "migrate:status", "migrate:rollback", "migrate", "make:crud Tag --fields=name:string", "check", "list", "build", "schedule:list", "queue:failed"):
            self.assertNotIn("ResourceWarning", self.shell(f"cd {shlex.quote(root)} && {lynpy} {command}"), command)

    def test_a_bootstrap_file_that_needs_the_tables(self) -> None:
        root = self.new("shop", "--minimal")
        self.lynpy("make:migration", "create_posts", root)
        with open(f"{root}/app/bootstrap.py", "a", encoding="utf-8") as fh:
            fh.write('\nfrom lyn import Db\n\nDb.connect(os.path.join(root, "database/app.sqlite"))\nDb.query("SELECT * FROM posts")\n')
        self.assertIn("Migrated", self.lynpy("migrate", root))
        self.write("app/bootstrap.py", "raise RuntimeError('no')\n", root)
        Db.reset()
        with self.assertRaisesRegex(RuntimeError, "no"):
            self.lynpy("migrate", root)

    def test_an_app_without_migrations(self) -> None:
        root = self.new("shop", "--minimal")
        self.assertIn("No migrations in", self.lynpy("migrate:status", root))
        self.assertIn("Nothing to migrate", self.lynpy("migrate", root))
        self.assertIn("Nothing to roll back", self.lynpy("migrate:rollback", root))


class CommandsTest(FirstInstallCase):
    def test_a_folder_without_an_app(self) -> None:
        os.mkdir("empty")
        os.chdir("empty")
        for args in (
            ["check"], ["serve"], ["build"], ["cache"], ["clear"], ["list"], ["migrate"], ["migrate:status"], ["migrate:rollback"], ["make:page", "x"],
            ["make:component", "X"], ["make:model", "X"], ["make:migration", "x"], ["make:crud", "X", "--fields=a:string"], ["ui:add", "DataTable"],
            ["ui:add", "--all"], ["schedule:list"], ["schedule:run"], ["queue:work", "--once"], ["queue:failed"],
        ):
            with self.subTest(args):
                said = self.lynpy(*args, code=1)
                self.assertEqual(said, f"Error: There is no lyn.json in {os.getcwd()} or above: lynpy new my-app makes an app\n")
        self.assertEqual(os.listdir("."), [])

    def test_from_a_folder_of_the_app(self) -> None:
        root = self.new("shop", "--minimal")
        os.chdir(f"{root}/ui/pages")
        self.lynpy("make:page", "hello")
        self.assertTrue(os.path.isfile(f"{root}/ui/pages/hello.lynpy"))
        self.assertIn("No problems in 5 files", self.lynpy("check"))
        # An app without lyn.json: its files say it
        os.chdir(self.root)
        self.write("old/ui/pages/index.lynpy", "def Index():\n    return <p>x</p>\n")
        self.assertIn("No problems in 1 files", self.lynpy("check", "old"))
        self.write("older/bootstrap.py", "")
        self.assertIn("No problems in 0 files", self.lynpy("check", "older"))

    def test_unknown_commands_and_options(self) -> None:
        self.assertEqual(self.lynpy("nosuch", code=1), "Unknown command nosuch: see lynpy help\n")
        self.assertIn("Unknown command nosuch", self.lynpy("help", "nosuch", code=1))
        root = self.new("shop", "--minimal")
        before = self.files(root)
        for args in (["make:page", "x", "--fast"], ["make:page", "x", "-f"], ["migrate", "--fast"], ["version", "--fast"], ["check", "-q"]):
            self.assertIn("has no option", self.lynpy(*args, code=1))
        self.assertEqual(self.files(root), before)

    def test_help_names_every_command(self) -> None:
        said = self.lynpy("help")
        for command in (
            "new", "serve", "check", "build", "clear", "migrate", "migrate:rollback", "migrate:status", "make:page", "make:component", "make:migration",
            "make:crud", "ui:list", "ui:add", "schedule:list", "schedule:run", "queue:work", "queue:failed", "version", "help", *Cli.COMMANDS,
        ):
            self.assertRegex(said, rf"(?m)^  lynpy {re.escape(command)}( |$)", command)
        self.assertEqual(self.lynpy("--help"), said)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(Cli.run([]), 0)
        self.assertEqual(out.getvalue(), said)
        one = self.lynpy("help", "make:crud")
        self.assertIn("--fields=name:string,price:float", one)
        self.assertNotIn("lynpy serve", one)
        self.assertEqual(self.lynpy("make:crud", "--help"), one)
        self.assertEqual(self.lynpy("version"), self.lynpy("--version"))

    def test_the_whole_ui_kit(self) -> None:
        root = self.new("shop", "--minimal")
        self.assertEqual(self.lynpy("ui:add", "--all", root).count("Added UI component"), 4)
        self.assertIn("exist(s) already", self.lynpy("ui:add", "--all", root, code=1))
        self.lynpy("ui:add", "--all", root, "--force")
        self.assertIn("No problems", self.lynpy("check", root))

    def test_empty_lists_say_so(self) -> None:
        root = self.new("shop")
        self.assertIn("No scheduled tasks", self.lynpy("schedule:list", root))
        self.assertIn("No failed jobs", self.lynpy("queue:failed", root))


class ProductionTest(FirstInstallCase):
    def setUp(self) -> None:
        super().setUp()
        for name in ("APP_ENV", "LYN_ENV", "APP_KEY"):
            os.environ.pop(name, None)

    def without_env(self) -> str:
        root = self.new()
        os.unlink(f"{root}/.env")
        for name in ("APP_ENV", "APP_KEY"):
            os.environ.pop(name, None)
        return root

    def test_a_built_app_is_in_production(self) -> None:
        root = self.without_env()
        App.from_config(root)
        self.assertFalse(Env.is_production())
        self.lynpy("build", root)
        App.from_config(root)
        self.assertTrue(Env.is_production())
        # Not when it is developed, or when its .env says where it is
        with patch.object(Config, "serving_for_development", True):
            App.from_config(root)
            self.assertFalse(Env.is_production())
        App.from_config(root, hot=True)
        self.assertFalse(Env.is_production())
        self.write(".env", "# APP_ENV=\nAPP_ENV=local\n", root)
        App.from_config(root)
        self.assertFalse(Env.is_production())
        self.write(".env", "APP_NAME=x\n", root)
        os.environ.pop("APP_ENV")
        App.from_config(root)
        self.assertTrue(Env.is_production())
        self.lynpy("clear", root)
        self.assertFalse(Config.load_file(root).was_built())
        os.makedirs(f"{root}/.lyn-cache/compiled")
        self.assertFalse(Config.load_file(root).was_built())

    def test_without_a_key_it_says_so_at_the_start(self) -> None:
        root = self.without_env()
        Auth.reset()
        logging.getLogger("lyn").setLevel(logging.WARNING)
        os.environ["APP_ENV"] = "production"
        with self.assertLogs("lyn", "WARNING") as logged:
            AppTester(app := App.from_config(root)).get("/about").assert_ok()
            app.serving()
            app.serving()
        self.assertEqual(sum("APP_KEY isn't set" in line for line in logged.output), 1)
        os.environ["APP_KEY"] = "k" * 64
        with self.assertNoLogs("lyn", "WARNING"):
            App.from_config(root).serving()

    def test_an_app_that_moved_with_its_cache(self) -> None:
        root = self.new()
        self.lynpy("build", root)
        moved = os.path.join(self.root, "moved")
        shutil.move(root, moved)
        self.write("ui/pages/about.lynpy", "def About():\n    return <p>changed</p>\n", moved)
        Db.reset()
        self.client(moved).get("/about").assert_ok().assert_see("changed")

    def test_the_log_of_a_mistake(self) -> None:
        root = self.new("shop", "--minimal")
        self.write("ui/pages/broken.lynpy", "def Broken():\n    return <p>{1 / 0}</p>\n", root)
        app = App.from_config(root, hot=True)
        logging.getLogger("lyn").setLevel(logging.ERROR)
        with self.assertLogs("lyn", "ERROR") as logged:
            AppTester(app).get("/broken", headers={"accept": "text/html"}).assert_status(500)
        said = logged.output[0]
        self.assertIn("ZeroDivisionError", said)
        self.assertEqual(said.count(f'File "{REPO}'), 0, said)
        self.write("ui/pages/broken.lynpy", "def Broken():\n    return <p>\n", root)
        with self.assertLogs("lyn", "ERROR") as logged:
            AppTester(app).get("/broken", headers={"accept": "text/html"}).assert_status(500)
        self.assertRegex(logged.output[0], r"\AERROR:lyn:\S+broken\.lynpy:\d+:\d+: [^\n]+\Z")


if __name__ == "__main__":
    unittest.main()
