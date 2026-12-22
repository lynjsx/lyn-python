"""Every code sample Studio and the Admin Console show runs: the hints, the Docs tab, the snippets to copy."""

from __future__ import annotations

import html
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from typing import Any
from unittest.mock import patch

from devtools_base import PASSWORD, DevtoolsCase, call, cookies, data
from test_devtools_studio import StudioCase
from lyn import App, Auth, Cache, Config, Db, Env, LiveHub, Mail, Middleware, Project, Queue, Schedule
from lyn.port_info import admin_docs, admin_text, fill, json_for_script, read_ui_file, studio_text
from lyn.service import Service
from lyn.ui.kit import UiKit

ADMIN = {"x-lyn-admin": "1", "origin": "http://localhost:8080", "sec-fetch-site": "same-origin"}
CSV = "\ufeffName,Email,Role,Title\nAnn,ann@x.io,lead,\"Lead, Ops\"\nBad,nope,member,\nAnn,ANN@x.io,member,\n"


def samples() -> list[tuple[str, str]]:
    """(section, code) of each block in the Docs tab."""
    return [(s["id"], html.unescape(m.group(1))) for s in admin_docs()["sections"] for m in re.finditer(r"<pre[^>]*>(.*?)</pre>", s["html"], re.DOTALL)]


def group_snippet(**values: Any) -> str:
    """As admin.html fills it in."""
    known = {"name": "Users & Team", "nameJson": '"Users & Team"', "iconJson": '"users"', "order": 2, "descriptionJson": '"Accounts"', "nextOrder": 30, "slug": "users-team", "slugIdent": "users_team", **values}
    return re.sub(r"\{(name|nameJson|iconJson|order|descriptionJson|nextOrder|slug|slugIdent)\}", lambda m: str(known[m.group(1)]), admin_text()["groupSnippet"])


class SamplesTest(StudioCase):
    def setUp(self) -> None:
        super().setUp()
        Db.connect(":memory:").execute(
            "CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT, email TEXT, password TEXT, role TEXT, title TEXT)"
        )
        Db.connection().execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, status TEXT)")
        Db.connection().execute("INSERT INTO orders (status) VALUES ('open'), ('done')")
        Db.table("users").insert({"name": "Root", "email": "root@x.io", "password": Auth.hash_password(PASSWORD, iterations=1000), "role": "admin"})

    def bootstrap(self, code: str) -> App:
        """An app whose bootstrap file is the sample."""
        self.write("app/bootstrap.py", code)
        return self.app({"bootstrap": "app/bootstrap.py"})

    def admin(self, app: App, method: str, path: str, body: Any = None, **headers: str) -> Any:
        res = call(app, method, path, {**ADMIN, **headers}, body)
        self.assertEqual(res.status, 200, res.body_string)
        return data(res)

    def sign_in(self, app: App) -> dict[str, str]:
        res = call(app, "POST", "/_lyn/admin/api/dev-login", ADMIN, {"id": 1})
        self.assertEqual(res.status, 200, res.body_string)
        return {"cookie": cookies(res)}

    def test_there_are_as_many_as_the_docs_have(self) -> None:
        self.assertEqual([s for s, _ in samples()], ["quickstart"] * 2 + ["discovery", "attributes", "groups"] + ["types"] * 4 + ["fields", "csv"] + ["rbac"] * 3 + ["security"])

    def test_the_quickstart(self) -> None:
        (_, setup), (_, items) = samples()[:2]
        self.write("ui/api/admin_endpoints.lynpy", items)
        app = self.bootstrap(setup)
        signed = self.sign_in(app)
        schema = self.admin(app, "GET", "/_lyn/admin/api/schema", **signed)
        self.assertEqual([g["name"] for g in schema["groups"]][:2], ["Dashboard", "Users"])
        self.assertEqual(data(call(app, "GET", "/api/admin/kpis")), {"healthy": True, "users": 1, "openOrders": 1})
        self.assertEqual([u["name"] for u in data(call(app, "GET", "/api/admin/users?role=admin"))["items"]], ["Root"])
        create = next(i["id"] for i in schema["items"] if i["title"] == "Create User")
        made = self.admin(app, "POST", "/_lyn/admin/api/invoke", {"id": create, "args": {"name": " Ann ", "email": "ANN@x.io", "role": "lead"}}, **signed)
        self.assertEqual((made["ok"], Db.table("users").where("email", "ann@x.io").first()["role"]), (True, "lead"))
        self.assertNotEqual(call(app, "POST", "/_lyn/rpc", {**ADMIN, "x-lyn-rpc": "1"}, {"fn": "create_admin_user", "args": ["x", "x@x.io"]}).status, 200)

    def test_the_other_whole_files(self) -> None:
        found = {s: c for s, c in samples() if s in ("attributes", "groups")}
        app = self.bootstrap(found["attributes"] + "\n" + found["groups"])
        signed = self.sign_in(app)
        schema = self.admin(app, "GET", "/_lyn/admin/api/schema", **signed)
        flush = next(i for i in schema["items"] if i["title"] == "Flush Application Cache")
        self.assertEqual((flush["kind"], flush["danger"], flush["submitLabel"]), ("admin_rpc", True, "Flush Cache"))
        out = self.admin(app, "POST", "/_lyn/admin/api/invoke", {"id": flush["id"], "args": {"tag": "routes", "dry_run": True}}, **signed)
        self.assertIn('"flushedKeys": 0', json.dumps(out))
        self.assertEqual([g["name"] for g in schema["groups"] if g["name"] != "Operations"], [])  # (tabs without items aren't shown)

    def test_what_is_found_by_itself(self) -> None:
        app = self.bootstrap(next(c for s, c in samples() if s == "discovery"))
        self.assertLess(call(app, "GET", "/_lyn/admin").status, 404)

    def test_return_shapes_and_single_functions(self) -> None:
        bodies = [c for s, c in samples() if s == "types"][:3]
        for n, body in enumerate(bodies):
            self.assertTrue(body.startswith("return "))
            self.write(f"ui/api/shape_{n}.lynpy", f"from lyn import route\n\n\n@route('/api/shape/{n}')\ndef shape_{n}():\n" + "".join(f"    {line}\n" for line in body.splitlines()))
        self.write("ui/api/prune.lynpy", [c for s, c in samples() if s == "types"][3])
        self.write("ui/api/role.lynpy", next(c for s, c in samples() if s == "fields"))
        app = self.app({"csrf": False})
        for n in range(3):
            self.assertEqual(call(app, "GET", f"/api/shape/{n}").status, 200)
        signed = self.sign_in(app)
        text = json.dumps(self.admin(app, "GET", "/_lyn/admin/api/schema", **signed))
        self.assertIn("Prune Live Events", text)
        res = call(app, "PATCH", "/api/admin/users/1/role", {**ADMIN, **signed}, {"role": "lead"})
        self.assertEqual((res.status, Db.table("users").where("id", 1).first()["role"]), (200, "lead"), res.body_string)
        self.assertEqual(call(app, "PATCH", "/api/admin/users/1/role", {**ADMIN, **signed}, {"role": "root"}).status, 403)  # (no admin any more)

    def test_the_csv_import(self) -> None:
        self.write("ui/api/importer.lynpy", next(c for s, c in samples() if s == "csv"))
        app = self.app()
        signed = self.sign_in(app)

        def send(dry: str) -> Any:
            body = (f'--b\r\nContent-Disposition: form-data; name="dry_run"\r\n\r\n{dry}\r\n--b\r\nContent-Disposition: form-data; name="file"; filename="a.csv"\r\nContent-Type: text/csv\r\n\r\n{CSV}\r\n--b--\r\n').encode()
            res = call(app, "POST", "/api/admin/users/import", {**ADMIN, **signed, "content-type": "multipart/form-data; boundary=b"}, body)
            self.assertEqual(res.status, 200, res.body_string)
            return data(res)

        tried = send("true")
        self.assertEqual((tried["dryRun"], tried["imported"], tried["skipped"], Db.table("users").count()), (True, 2, 1, 1))
        done = send("false")
        self.assertEqual((done["dryRun"], done["imported"], done["skipped"]), (False, 1, 2))
        ann = Db.table("users").where("email", "ann@x.io").first()
        self.assertEqual((ann["title"], ann["role"]), ("Lead, Ops", "lead"))

    def test_permissions(self) -> None:
        markup, card, header = (c for s, c in samples() if s == "rbac")
        pieces = [p for p in re.split(r"(?m)^#.*\n", markup) if p.strip()]
        self.assertEqual(len(pieces), 3)
        body = "".join(f"            {line}\n" for line in "\n".join(pieces).splitlines())
        self.write("ui/components/SprintAnalyticsCard.lynpy", card)
        self.write("ui/components/TaskHeader.lynpy", header.replace("def TaskHeader(task):\n", "def TaskHeader(task):\n    open_create = open_columns = lambda: None\n"))
        self.write("ui/pages/tasks.lynpy", "def delete_task(id: int):\n    return id\n\n\ndef Tasks():\n    task = {\"id\": 1, \"title\": \"First\"}\n    project_id = 7\n    return (\n        <main>\n" + body + "            <TaskHeader task={task} />\n        </main>\n    )\n")
        app = self.app()
        self.assertEqual([str(e) for e in app.project.check()], [])
        page = call(app, "GET", "/tasks").body_string
        self.assertIn("First", page)
        self.assertIn("Read-only", page)
        self.assertNotIn("Delete Task", page)
        self.assertNotIn("New Task</button>", page.split("<script", 1)[0])

    def test_the_production_options(self) -> None:
        code = next(c for s, c in samples() if s == "security")
        options = re.split(r"(?m)^# Option \d", code)[1:]
        self.assertEqual(len(options), 4)
        for n, option in enumerate(options):
            with self.subTest(n + 1):
                os.environ["LYN_ENV"] = "production"
                self.addCleanup(os.environ.pop, "LYN_ENV", None)
                if n == 3:
                    # The hash its comment says to make, in the form its comment shows
                    made = Auth.hash_password("secret")
                    self.assertRegex(made, r"^pbkdf2\$600000\$[^$]+\$[^$]+$")
                    self.assertIn("LYN_ADMIN_PASSWORD_HASH=pbkdf2$600000$...", option)
                    os.environ.update({"LYN_ADMIN_EMAIL": "ops@acme.com", "LYN_ADMIN_PASSWORD_HASH": made})
                app = App(Project(Config.load_file(self.app(hot=False).project.config.root)))
                exec(compile("#" + option, f"option {n + 1}", "exec"), {"app": app, "verify_admin": lambda email, password: password == "yes"})
                prefix = "/internal/admin" if n == 2 else "/_lyn/admin"
                res = call(app, "GET", prefix, {"host": "admin.acme.com"})
                self.assertLess(res.status, 404)
                if n == 3:
                    login = {**ADMIN, "origin": "http://localhost"}
                    for password, status in (("secret", 200), ("other", 401)):
                        got = call(app, "POST", "/_lyn/admin/api/login", {**login, "host": "localhost"}, {"email": "ops@acme.com", "password": password})
                        self.assertEqual(got.status, status, got.body_string)
                    del os.environ["LYN_ADMIN_PASSWORD_HASH"], os.environ["LYN_ADMIN_EMAIL"]

    def test_the_empty_state_and_the_group_snippet(self) -> None:
        self.write("ui/api/first.lynpy", admin_text()["emptyCode"].replace("...", "return {'items': []}"))
        setup, item = re.split(r"(?m)^# Add another.*\n", group_snippet())
        self.write("ui/api/second.lynpy", item)
        app = self.bootstrap(setup)
        text = json.dumps(self.admin(app, "GET", "/_lyn/admin/api/schema", **self.sign_in(app)))
        for title in ("All Users", "Import Users CSV", "New Panel", "Users & Team"):
            self.assertIn(title, text)
        self.assertEqual(data(call(app, "GET", "/api/admin/users-team/example")), {"items": []})
        self.assertIn("app/bootstrap.py", admin_text()["groupSnippet"])

    def test_studios_hints(self) -> None:
        text = studio_text()
        code = {html.unescape(m) for t in text.values() for m in re.findall(r"<code>(.*?)</code>", t)}
        self.addCleanup(Service.reset)
        self.addCleanup(Queue.reset)
        app = self.app()
        ran = []
        names = {"Env": Env, "Cache": Cache, "Db": Db, "Auth": Auth, "Service": Service, "Queue": Queue, "app": app, "Live": LiveHub, "Schedule": Schedule, "clean_up": lambda: None, "Mail": Mail, "key": "k", "fn": lambda: "slow", "seconds": 5}
        os.makedirs(os.path.join(self.root, "database"))
        before = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, before)
        for piece in sorted(code):
            if "..." in piece or piece.startswith(("@", '"', "job.")) or "(" not in piece:
                piece = piece.replace("table=...", 'table="people"').replace("{...}", '{"to": "a@x.io"}').replace("http://...", "http://127.0.0.1:9").replace("to=..., subject=..., html=...", 'to="a@x.io", subject="Hi", html="<p>x</p>"').replace("app.use(...)", "app.use(Auth.security_headers_middleware())")
            if piece.startswith(("@", '"')) or "(" not in piece:
                continue
            if piece.startswith("job."):
                seen = []
                Queue.define("sample", lambda payload, job: seen.append(eval(piece, {"job": job, "pct": 50, "message": "half"})))
                Queue.dispatch("sample")
                while Queue.work_next():
                    pass
                self.assertEqual(len(seen), 1)
            else:
                eval(piece, names)
            ran.append(piece.split("(")[0])
        self.assertEqual(sorted(ran), ["Auth.configure", "Cache.remember", "Db.connect", "Env.load", "Live.channel", "Live.notify", "Mail.deliver", "Queue.dispatch", "Schedule.daily_at", "Service.register", "app.use", "job.progress"])
        self.assertIn("app/bootstrap.py", text["dbNotConnected"])
        path = UiKit.install(text["bundlePlaceholder"].replace("...", "return <p>{title}</p>"), self.folder())
        self.assertEqual(os.path.basename(path), "MyCard.lynpy")

    def test_the_built_in_middleware(self) -> None:
        app = self.app()
        rows = data(call(app, "GET", "/_lyn/studio/api/middlewares", {"x-lyn-studio": "1"}))["builtin"]
        decorators = []
        for row in rows:
            if row["usage"].startswith("app.use"):
                exec(row["usage"], {"app": app, "Auth": Auth})
            else:
                decorators += row["usage"].split(" or ")
        self.assertEqual(len(decorators), 5)
        Middleware.define("verified", lambda request, next: next(request))
        self.write("ui/api/guarded.lynpy", "from lyn import auth, middleware, permission, rate_limit, route\n" + "".join(f"\n\n{d}\n@route('/g/{n}')\ndef g{n}():\n    return {n}\n" for n, d in enumerate(decorators)))
        self.assertEqual([call(app, "GET", f"/g/{n}").status for n in range(5)], [401, 401, 200, 401, 200])
        self.assertEqual(call(app, "GET", "/g/2", {"origin": "https://app.example"}).headers["access-control-allow-origin"], "https://app.example")


class PageDataTest(DevtoolsCase):
    """What the pages are given is JSON no value can break out of, or break."""

    ODD = ["</script><script>alert(1)</script>", "<!--", 'a"b\\"c\\', "it's", "\u2028\u2029", "é\0\n\r\t", "\U0001f600", "\ud800", "a\udcffb", "&lt;", "__LOGIN_JSON__", "\\u0022"]

    def test_values_come_back_as_they_were(self) -> None:
        for value in (self.ODD, {v: v for v in self.ODD}, None, 2**60, 1.5, [], {}):
            text = json_for_script(value)
            self.assertNotRegex(text, r"[<>&']")
            self.assertEqual(json.loads(text), value)

    @unittest.skipUnless(shutil.which("node"), "needs node")
    def test_the_pages_scripts_parse_whatever_an_app_is_called(self) -> None:
        self.users(*[(name.replace("\ud800", "").replace("\udcff", ""), "admin") for name in self.ODD])
        Db.connection().execute("UPDATE users SET name = CAST(x'41ff42' AS TEXT) WHERE id = 1")
        app = self.app({"name": "</script>'\"\\ \u2028"})
        login = call(app, "GET", "/_lyn/admin/login").body_string
        cookie = cookies(call(app, "POST", "/_lyn/admin/api/dev-login", ADMIN, {"id": 1}))
        pages = {
            "studio": call(app, "GET", "/_lyn/studio").body_string,
            "login": login,
            "console": call(app, "GET", "/_lyn/admin", {"cookie": cookie}).body_string,
        }
        self.assertIn("A\ufffdB", login)
        for name, page in pages.items():
            with self.subTest(name):
                scripts = re.findall(r"<script(?![^>]*\bsrc=)(?![^>]*json)[^>]*>(.*?)</script>", page, re.DOTALL)
                self.assertGreater(sum(map(len, scripts)), 2000)
                self.assertNotRegex(page, r"const \w+ = ;")
                with tempfile.TemporaryDirectory() as tmp:
                    for n, script in enumerate(scripts):
                        path = os.path.join(tmp, f"{n}.js")
                        with open(path, "w", encoding="utf-8") as fh:
                            fh.write(script)
                        out = subprocess.run(["node", "--check", path], capture_output=True, text=True, timeout=60)
                        self.assertEqual(out.returncode, 0, out.stderr[:500])

    def test_a_page_without_values_and_docs_that_are_gone(self) -> None:
        self.assertEqual(fill("a __X__", {}), "a __X__")
        for content in (None, "junk", "[]"):
            path = os.path.join(self.root, "docs.json") if content is None else self.write("docs.json", content)
            with patch("lyn.port_info.ADMIN_DOCS_FILE", path):
                self.assertEqual(admin_docs(), {"sections": []})
        self.assertIn("__STUDIO_GRAPH_JS__", read_ui_file("studio.html"))


if __name__ == "__main__":
    unittest.main()
