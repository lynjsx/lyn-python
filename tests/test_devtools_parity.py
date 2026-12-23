"""Studio, the Admin Console and the project layout are the same in every Lyn port (docs/studio-api.md,
docs/project-structure.md): the shared page files, the API contract's shapes and guards, and what `lynpy new` writes."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
import unittest

from lyn import App, AppTester, Auth, Config, Db, Project
from lyn.http.request import Request
from lyn.port_info import ADMIN_FEATURES, DEVUI_DIR, STUDIO_FEATURES, admin_text, fill, read_ui_file
from lyn.scaffold import PRESETS, app_name, new_project
from lyn.studio import Studio

# sha256 of lyn-php's src/Dev/ui files: every port serves these exact bytes
SHARED = {
    "studio.html": "1af507295f019ce5d2013dccbcea52c4df0565350ab44c1b7bfd67b395355c7c",
    "studio-graph.js": "7fa92d536a4584e9d39c6a51505d993c2cf44e47338fc7f1133c532c4e035125",
    "admin.html": "f9b534977f4673dbffa9e72bfd425f4fba7b3fb0e84acf7d586c30bf368269ec",
    "admin-login.html": "5220f7b6c6574481085bf999c6433bf12d7172de22af5c00d9eecd8f4c4ddc14",
    "admin-forbidden.html": "0bed1b8ecdfe8ff33415ce8d042afc007ca486075eadeed1a5bd02b8ab32e16a",
}
PLACEHOLDER = re.compile(r"__[A-Z][A-Z_]*__")
STUDIO = {"X-Lyn-Studio": "1", "Host": "localhost"}
SAME = {**STUDIO, "Sec-Fetch-Site": "same-origin", "Origin": "http://localhost"}
INDEX = "def Index():\n    return <p>hi</p>\n"
SECRET = "parity-test-secret-32-bytes-or-more!!"


def _lyn_php_ui() -> str | None:
    """lyn-php's page folder, when a checkout is next to this one (LYN_PHP_UI names another)."""
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for path in (os.environ.get("LYN_PHP_UI"), os.path.join(here, "..", "lyn-php", "src", "Dev", "ui")):
        if path and os.path.isfile(os.path.join(path, "studio.html")):
            return path
    return None


def matches_template(template: str, served: str) -> bool:
    """The served page is the file with only its placeholders filled in."""
    parts = PLACEHOLDER.split(template)
    return re.fullmatch("(?s)" + "(.*?)".join(re.escape(p) for p in parts), served) is not None


def _project_dir(test: unittest.TestCase, lyn_json: dict | None = None) -> str:
    tmp = tempfile.TemporaryDirectory()
    test.addCleanup(tmp.cleanup)
    os.makedirs(os.path.join(tmp.name, "ui", "pages"))
    with open(os.path.join(tmp.name, "ui", "pages", "index.lynpy"), "w", encoding="utf-8") as fh:
        fh.write(INDEX)
    if lyn_json is not None:
        with open(os.path.join(tmp.name, "lyn.json"), "w", encoding="utf-8") as fh:
            json.dump(lyn_json, fh)
    return tmp.name


class SharedPagesTest(unittest.TestCase):
    def test_the_copies_are_lyn_phps_files(self) -> None:
        for name, digest in SHARED.items():
            with open(os.path.join(DEVUI_DIR, name), "rb") as fh:
                self.assertEqual(hashlib.sha256(fh.read()).hexdigest(), digest, name)
        php = _lyn_php_ui()
        if php is None:
            self.skipTest("no lyn-php checkout next to this one to compare with")
        for name in SHARED:
            with open(os.path.join(DEVUI_DIR, name), "rb") as a, open(os.path.join(php, name), "rb") as b:
                self.assertEqual(a.read(), b.read(), f"{name} differs from lyn-php's")

    def test_fill_is_one_pass(self) -> None:
        self.assertEqual(fill("__A__ __B__", {"__A__": "__B__", "__B__": "x"}), "__B__ x")


class ServedPagesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = _project_dir(self, {"name": "Shop <&>"})
        self.addCleanup(Db.reset)
        self.addCleanup(Auth.reset)
        Auth.set_secret(SECRET)

    def app(self) -> App:
        return App(Project(Config.load_file(self.root))).hot()

    def test_studio_page_is_the_file_with_the_graph_put_in(self) -> None:
        body = AppTester(self.app()).get("/_lyn/studio", headers={"Host": "localhost"}).assert_ok().body
        self.assertTrue(matches_template(read_ui_file("studio.html"), body))
        self.assertIn(read_ui_file("studio-graph.js"), body)
        self.assertNotIn("__STUDIO_GRAPH_JS__", body)

    def test_admin_pages_are_the_files_with_the_values_put_in(self) -> None:
        admin = self.app()._admin
        self.assertEqual(admin.title, "Shop <&> Admin")
        console = admin._render_html()
        self.assertTrue(matches_template(read_ui_file("admin.html"), console))
        self.assertIn("Shop &lt;&amp;&gt; Admin", console)
        self.assertIn('"/_lyn/admin"', console)
        login = admin._render_login_html()
        self.assertTrue(matches_template(read_ui_file("admin-login.html"), login))
        self.assertIn('"devAccounts":[]', login.replace(" ", ""))
        forbidden = admin._render_forbidden_html("<x>")
        self.assertTrue(matches_template(read_ui_file("admin-forbidden.html"), forbidden))
        self.assertIn("&lt;x&gt;", forbidden)
        for page in (console, login, forbidden):
            self.assertIsNone(PLACEHOLDER.search(page.replace("__proto__", "")))

    def test_default_title(self) -> None:
        root = _project_dir(self)
        self.assertEqual(App(Project(Config(root=root))).hot()._admin.title, "Lyn Admin")


class StudioContractTest(unittest.TestCase):
    ACTIONS = (
        "overview", "env/reveal", "routes", "graph", "services", "middlewares", "impersonation",
        "impersonation/start", "impersonation/stop", "db/tables", "db/rows", "db/query", "migrations",
        "migrations/run", "migrations/rollback", "queue", "queue/work", "queue/retry", "queue/forget", "cache",
        "cache/forget", "cache/flush", "profiler", "profiler/clear", "diagnostics", "ui/catalog", "ui/remote",
        "ui/remote/preview", "ui/remote/demo", "ui/remote/install", "ui/add", "ui/crud", "ui/export", "ui/install",
        "db/connections", "live", "live/send", "schedules", "schedules/run", "mail", "mail/message", "mail/clear",
    )  # fmt: skip

    def setUp(self) -> None:
        root = _project_dir(self)
        self.addCleanup(Db.reset)
        # Refusals are logged (the answer is a bare 404): quiet here
        logging.getLogger("lyn.studio").disabled = True
        self.addCleanup(setattr, logging.getLogger("lyn.studio"), "disabled", False)
        db = Db.connect(":memory:")
        db.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT)")
        db.execute("INSERT INTO notes (body) VALUES ('one'), ('two')")
        cfg = Config(root=root)
        cfg.hot_reload = True
        self.app = App(Project(cfg))
        self.http = AppTester(self.app)

    def kinds(self) -> dict[str, str]:
        return {name: kind for name, (kind, _fn) in self.app._studio._actions().items()}

    def test_every_action_of_the_contract_is_there(self) -> None:
        self.assertEqual(sorted(self.kinds()), sorted(self.ACTIONS))

    def test_overview_shape(self) -> None:
        data = self.http.get("/_lyn/studio/api/overview", headers=STUDIO).assert_ok().json
        self.assertEqual((data["framework"]["id"], data["framework"]["fileExt"]), ("lyn-python", ".lynpy"))
        self.assertEqual(data["features"], STUDIO_FEATURES)
        self.assertEqual(len(STUDIO_FEATURES), 29)
        self.assertEqual([f for f in STUDIO_FEATURES if "workflows" in f or "traces" in f], [])
        for key in ("envEmpty", "cacheEmpty", "servicesEmpty"):
            self.assertIn(key, data["text"])

    def test_reads_need_the_header_and_this_site(self) -> None:
        for name, kind in self.kinds().items():
            if kind != Studio.READ:
                continue
            url = f"/_lyn/studio/api/{name}" + ("?table=notes" if name == "db/rows" else "")
            with self.subTest(name):
                self.assertEqual(self.http.get(url, headers={"Host": "localhost"}).status, 403)
                self.assertEqual(self.http.get(url, headers={**STUDIO, "Sec-Fetch-Site": "cross-site"}).status, 404)
                self.assertEqual(self.http.get(url, headers={**STUDIO, "Origin": "https://evil.example"}).status, 404)
                self.assertEqual(self.http.get(url, headers={**STUDIO, "Origin": "null"}).status, 404)
                self.assertEqual(self.http.get(url, headers={**STUDIO, "Host": "evil.example"}).status, 404)
                self.assertEqual(self.http.get(url, headers={**STUDIO, "Sec-Fetch-Site": "same-site"}).status, 403)
                self.assertNotIn(self.http.get(url, headers=SAME).status, (403, 404, 405))

    def test_mutations_need_post_json_the_header_and_this_site(self) -> None:
        for name, kind in self.kinds().items():
            if kind != Studio.MUTATION:
                continue
            url = f"/_lyn/studio/api/{name}"
            with self.subTest(name):
                self.assertEqual(self.http.get(url, headers=STUDIO).status, 405)
                self.assertEqual(self.http.post_json(url, {}, headers={"Host": "localhost"}).status, 403)
                self.assertEqual(self.http.post(url, {"a": "1"}, headers=STUDIO).status, 415)
                self.assertEqual(self.http.post_json(url, {}, headers={**STUDIO, "Sec-Fetch-Site": "cross-site"}).status, 404)
                self.assertEqual(self.http.post_json(url, {}, headers={**STUDIO, "Origin": "null"}).status, 404)
                self.assertEqual(self.http.post_json(url, {}, headers={**STUDIO, "Sec-Fetch-Site": "same-site"}).status, 403)

    def test_calls_that_fetch_code_and_the_demo_frame(self) -> None:
        calls = [n for n, k in self.kinds().items() if k == Studio.CALL]
        self.assertEqual(sorted(calls), ["live", "mail", "mail/message", "ui/remote", "ui/remote/preview"])
        for name in calls:
            with self.subTest(name):
                self.assertEqual(self.http.get(f"/_lyn/studio/api/{name}", headers={"Host": "localhost"}).status, 403)
        frame = "/_lyn/studio/api/ui/remote/demo?name=x"
        self.assertEqual(self.http.get(frame, headers={"Host": "localhost"}).status, 403)
        self.assertEqual(self.http.get(frame, headers={"Host": "localhost", "Sec-Fetch-Site": "same-site"}).status, 403)

    def test_other_machines_get_404(self) -> None:
        req = Request.build(method="GET", path="/_lyn/studio/api/overview", headers=STUDIO, remote_ip="203.0.113.9")
        self.assertEqual(self.app.handle(req).status, 404)
        self.app.studio(guard=lambda r: True)
        self.assertEqual(self.app.handle(req).status, 200)
        self.app.studio(guard=lambda r: {"id": 1})  # only True opens Studio
        self.assertEqual(self.app.handle(req).status, 404)

    def test_sql_runner_is_read_only_unless_writes_are_allowed(self) -> None:
        url = "/_lyn/studio/api/db/query"
        read = self.http.post_json(url, {"sql": "SELECT body FROM notes ORDER BY id"}, headers=STUDIO).assert_ok().json
        self.assertEqual([r["body"] for r in read["rows"]], ["one", "two"])
        for sql in ("DELETE FROM notes", "UPDATE notes SET body = 'x'", "SELECT 1; DELETE FROM notes",
                    "WITH x AS (SELECT 1) DELETE FROM notes", "PRAGMA writable_schema = 1"):  # fmt: skip
            with self.subTest(sql):
                self.assertEqual(self.http.post_json(url, {"sql": sql}, headers=STUDIO).status, 403)
        self.assertEqual(Db.connection().query("SELECT COUNT(*) AS n FROM notes")[0]["n"], 2)
        self.http.post_json(url, {"sql": "DELETE FROM notes WHERE id = 1", "allowWrite": True}, headers=STUDIO).assert_ok()
        self.assertEqual(Db.connection().query("SELECT COUNT(*) AS n FROM notes")[0]["n"], 1)
        refused = self.http.post_json(url, {"sql": "DELETE FROM notes", "allowWrite": "yes"}, headers=STUDIO)
        self.assertEqual(refused.status, 422)
        self.assertEqual(Db.connection().query("SELECT COUNT(*) AS n FROM notes")[0]["n"], 1)


class AdminContractTest(unittest.TestCase):
    def setUp(self) -> None:
        root = _project_dir(self)
        self.addCleanup(Db.reset)
        self.addCleanup(Auth.reset)
        Auth.set_secret(SECRET)
        self.http = AppTester(App(Project(Config(root=root))).admin(guard=lambda req: True)).with_header("X-Lyn-Admin", "1")

    def test_schema_and_docs(self) -> None:
        schema = self.http.get("/_lyn/admin/api/schema").assert_ok().json
        self.assertEqual(schema["framework"]["id"], "lyn-python")
        self.assertEqual(schema["features"], ADMIN_FEATURES)
        self.assertEqual(set(schema["text"]), set(admin_text()))
        docs = self.http.get("/_lyn/admin/api/docs").assert_ok().json
        ids = [s["id"] for s in docs["sections"]]
        self.assertEqual(ids, ["quickstart", "discovery", "attributes", "groups", "types", "fields", "csv", "rbac", "security"])
        for section in docs["sections"]:
            self.assertTrue(section["label"] and section["html"], section["id"])
            self.assertNotRegex(section["html"], r"#\[|\$this|\w-&gt;\w|<\?php|composer", section["id"])
        self.assertEqual(self.http.post_json("/_lyn/admin/api/docs", {}).status, 405)


class ProjectLayoutTest(unittest.TestCase):
    KEYS = ["name", "sources", "pages", "components", "extension", "public", "cache", "navigation", "bootstrap", "database",
            "migrations", "port"]  # fmt: skip

    def test_every_preset_writes_the_standard_layout(self) -> None:
        for preset in PRESETS:
            with self.subTest(preset):
                files = new_project(preset, "20261222000000", "My Shop")
                cfg = json.loads(files["lyn.json"])
                self.assertEqual(list(cfg), self.KEYS)
                self.assertEqual((cfg["name"], cfg["bootstrap"], cfg["database"]), ("My Shop", "app/bootstrap.py", "database/app.sqlite"))
                for path in (".env", ".gitignore", "app/bootstrap.py", "public/style.css", "database/migrations/.gitkeep"):
                    self.assertIn(path, files)
                self.assertTrue(any(p.startswith("ui/pages/") for p in files))
                self.assertTrue(any(p.startswith("ui/components/") for p in files))
                self.assertRegex(files[".env"], r"(?m)^APP_KEY=[0-9a-f]{64}$")
                self.assertIn(".env", files[".gitignore"].split())
                self.assertIn("database/*.sqlite", files[".gitignore"].split())
        self.assertNotEqual(new_project("minimal", "1", "A")[".env"], new_project("minimal", "1", "A")[".env"])

    def test_name_comes_from_the_folder(self) -> None:
        self.assertEqual(app_name("/x/my-shop"), "My Shop")
        self.assertEqual(app_name("/x/blog_2"), "Blog 2")

    def test_the_keys_are_read(self) -> None:
        root = _project_dir(
            self, {"name": "Shop", "components": "ui/parts", "database": "data/db.sqlite", "migrations": "db/m", "port": 9001}
        )
        cfg = Config.load_file(root)
        self.assertEqual((cfg.name, cfg.port), ("Shop", 9001))
        self.assertEqual(cfg.components_path, os.path.join(root, "ui", "parts"))
        self.assertEqual(cfg.migrations_path, os.path.join(root, "db", "m"))
        self.assertEqual(cfg.database_path, os.path.join(root, "data", "db.sqlite"))
        self.addCleanup(Db.reset)
        Project(cfg)
        Db.connection().query("SELECT 1")
        self.assertTrue(os.path.isfile(os.path.join(root, "data", "db.sqlite")))

    def test_pages_import_the_modules_in_app(self) -> None:
        root = _project_dir(self, {"bootstrap": "app/bootstrap.py"})
        os.makedirs(os.path.join(root, "app"))
        with open(os.path.join(root, "ui", "pages", "index.lynpy"), "w", encoding="utf-8") as fh:
            fh.write("from parity_new_store import WORD\n\n\ndef Index():\n    return <p>{WORD}</p>\n")
        with open(os.path.join(root, "app", "parity_new_store.py"), "w", encoding="utf-8") as fh:
            fh.write("WORD = 'new'\n")
        with open(os.path.join(root, "app", "bootstrap.py"), "w", encoding="utf-8") as fh:
            fh.write("from parity_new_store import WORD\n")
        self.addCleanup(Db.reset)
        AppTester(App.from_config(root)).get("/").assert_ok().assert_see("<p>new</p>")

    def test_a_project_in_the_old_layout_still_works(self) -> None:
        # Before: bootstrap.py and the app's modules at the root, and none of the newer keys
        root = _project_dir(self, {"sources": ["ui"], "pages": "ui/pages", "cache": ".lyn-cache", "navigation": "spa", "bootstrap": "bootstrap.py"})
        with open(os.path.join(root, "ui", "pages", "index.lynpy"), "w", encoding="utf-8") as fh:
            fh.write("from parity_old_store import WORD\n\n\ndef Index():\n    return <p>{WORD}</p>\n")
        with open(os.path.join(root, "parity_old_store.py"), "w", encoding="utf-8") as fh:
            fh.write("WORD = 'old'\n")
        with open(os.path.join(root, "bootstrap.py"), "w", encoding="utf-8") as fh:
            fh.write("import os\nos.environ['LYN_PARITY_OLD'] = '1'\n")
        self.addCleanup(os.environ.pop, "LYN_PARITY_OLD", None)
        self.addCleanup(Db.reset)
        AppTester(App.from_config(root)).get("/").assert_ok().assert_see("<p>old</p>")
        self.assertEqual(os.environ.get("LYN_PARITY_OLD"), "1")


if __name__ == "__main__":
    unittest.main()
