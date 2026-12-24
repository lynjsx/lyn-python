"""Comprehensive tests for the built-in `/_lyn/admin` Application Admin Console."""

from __future__ import annotations

import json
import os
import re
import tempfile
import unittest

from lyn import Admin, AdminPanel, App, AppTester, Auth, Config, Db, Env, LynError, Permissions, Project
from lyn.http.request import Request

TASKBOARD_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "examples", "taskboard"))

_ENV_KEYS = (
    "APP_ENV",
    "LYN_ENV",
    "LYN_ADMIN_USER",
    "LYN_ADMIN_EMAIL",
    "LYN_ADMIN_PASSWORD",
    "LYN_ADMIN_PASSWORD_HASH",
    "LYN_ADMIN_HOSTS",
    "LYN_APP_SECRET",
)


class AdminPanelTest(unittest.TestCase):
    def setUp(self) -> None:
        self._saved_env = {k: os.environ.get(k) for k in _ENV_KEYS}
        for k in _ENV_KEYS:
            os.environ.pop(k, None)
        Db.reset()
        Auth.reset()
        Admin.reset()
        Permissions.reset()
        AdminPanel.reset_login_limiter()
        Auth.set_secret("admin-panel-test-secret-32-bytes-or-more")

    def tearDown(self) -> None:
        Db.reset()
        Auth.reset()
        Admin.reset()
        Permissions.reset()
        AdminPanel.reset_login_limiter()
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def _build_demo_project(self, tmp: str) -> Project:
        os.makedirs(os.path.join(tmp, "ui", "pages"), exist_ok=True)
        os.makedirs(os.path.join(tmp, "ui", "api"), exist_ok=True)
        with open(os.path.join(tmp, "lyn.json"), "w", encoding="utf-8") as fh:
            json.dump({"sources": ["ui"], "pages": "ui/pages", "cache": ".lyn-cache", "navigation": "spa"}, fh)

        with open(os.path.join(tmp, "ui", "pages", "index.lynpy"), "w", encoding="utf-8") as fh:
            fh.write(
                '''
# Public non-admin RPC (should NOT be discovered unless include_all=True)
def public_ping():
    return "pong"


# Public RPC annotated with @admin
@admin(group="Maintenance", type=Admin.ACTION, title="Reset Counter", confirm="Reset now?", danger=True)
def admin_reset_counter(seed: int = 0):
    return {"resetTo": seed}


def Index():
    n = state(0)
    return (
        <div>
            <h1>Admin Demo</h1>
            <button onClick={lambda: (n := admin_reset_counter(5))}>Reset</button>
            <button onClick={lambda: public_ping()}>Ping</button>
        </div>
    )
'''
            )

        with open(os.path.join(tmp, "ui", "api", "admin_api.lynpy"), "w", encoding="utf-8") as fh:
            fh.write(
                '''
from lyn.http.request import Request
from lyn.http.uploaded_file import UploadedFile


@admin(group="Overview", type=Admin.STATS, title="System KPIs", order=1, group_order=1)
@route("/api/kpis")
def kpis():
    """Fetch workspace KPI counters."""
    return {"users": 12, "active": 9, "healthy": True}


@admin(
    group="Users",
    type=Admin.TABLE,
    title="All Users",
    order=1,
    group_order=2,
    columns=["id", "name", "role"],
    fields={"role": {"type": "select", "options": ["admin", "member"]}},
)
@route("/api/users")
def list_users(role: str = ""):
    all_rows = [
        {"id": 1, "name": "Alice", "role": "admin"},
        {"id": 2, "name": "Bob", "role": "member"},
    ]
    return all_rows if role == "" else [u for u in all_rows if u["role"] == role]


# Convention auto-discovered endpoint (no @admin, matches /api/admin/*)
@route("/api/admin/reports/summary")
def reports_summary():
    return {"totalReports": 4}


# Explicitly hidden despite /api/admin/* path
@admin(hidden=True)
@route("/api/admin/internal-secret")
def internal_secret():
    return {"secret": True}


# Admin-only .lynpy function (NOT called by JSX, NOT @route -> admin_rpc)
@admin(
    group="Users",
    type=Admin.FORM,
    title="Create User",
    order=2,
    ability="super_admin",
    fields={"role": {"type": "select", "options": ["admin", "member"]}},
)
def create_user_admin(name: str, email: str, role: str = "member", req: Request | None = None):
    clean = validate(
        {"name": name.strip(), "email": email.strip()},
        {"name": "required|min:2", "email": "required|email"},
    )
    return {"created": clean["name"], "email": clean["email"], "role": role, "hadReq": req is not None}


# CSV Import endpoint with UploadedFile + bool dry_run
@admin(group="Users", type=Admin.IMPORT, title="Import Users CSV", icon="upload", order=3, columns=["name", "email", "role"])
@route("/api/admin/import", method="POST")
def import_csv(file: UploadedFile, dry_run: bool = True):
    raw = file.text().strip()
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    return {"name": file.filename, "dryRun": dry_run, "imported": max(0, len(lines) - 1)}
'''
            )

        Admin.group("Users", icon="users", order=2, description="Manage user accounts")
        Admin.register(
            id="flush_cache_demo",
            handler=lambda prefix="all": {"flushed": prefix},
            group="Maintenance",
            type=Admin.ACTION,
            title="Flush Cache",
            danger=True,
        )

        project = Project.from_config(tmp)
        self.assertEqual(project.check(), [])
        return project

    def test_invalid_admin_type_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            Admin(group="Users", type="invalid_type")

    def test_discovery_ui_security_invoke_and_csv_upload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = self._build_demo_project(tmp)

            # 1. Disabled by default when neither hot() nor admin() is called
            plain = AppTester(App(project))
            plain.get(AdminPanel.PREFIX).assert_status(404)

            # 2. Enabled in dev via hot() (no DB / no env password -> direct loopback access)
            dev_app = App(project).hot()
            t = AppTester(dev_app)

            page = t.get(AdminPanel.PREFIX).assert_ok()
            page.assert_see("Lyn Admin")
            page.assert_see('class="lyn-mark"')
            page.assert_see('id="toggle-theme"')
            page.assert_see('id="toggle-sidebar"')
            page.assert_see("lyn_studio_theme")
            page.assert_see("X-Lyn-Admin")
            page.assert_see("const jsArg =")
            page.assert_see('<svg class="ico"')
            page.assert_see('id="btn-docs"')
            page.assert_see('data-tab="docs"')
            page.assert_see("function renderDocs(")
            page.assert_see("function renderSidebar(")
            page.assert_see('class="side-docs-head"')
            page.assert_see('class="side-docs-list"')
            page.assert_see("function renderGroupDocsCard(")
            page.assert_see('id="btn-tab-docs"')
            page.assert_see('id="docs-search"')
            # The Docs tab's content comes from the API, in Python
            docs = t.get(f"{AdminPanel.PREFIX}/api/docs", headers={"X-Lyn-Admin": "1"}).assert_ok().json
            html = "".join(sec["html"] for sec in docs["sections"])
            for text in ("Live Discovery Inspector", "Interactive Built-in SVG Icon Gallery",
                         "Production-Ready CSV Import Endpoint Recipe", "Troubleshooting &amp; Common Gotchas", "@admin("):
                self.assertIn(text, html)
            # Zero Unicode/emoji UI glyphs
            for forbidden in ("☰", "☀", "⚠", "⚙", "↻", "↗", "▶", "⤓"):
                self.assertNotIn(forbidden, page.body)
            self.assertIsNone(re.search(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]", page.body))

            self.assertEqual(page.header("x-frame-options"), "DENY")
            self.assertEqual(page.header("cache-control"), "no-store")
            self.assertIn("frame-ancestors 'none'", page.header("content-security-policy") or "")

            # 3. Schema API CSRF & Host guards
            t.get(f"{AdminPanel.PREFIX}/api/schema").assert_status(403)
            t.get(
                f"{AdminPanel.PREFIX}/api/schema",
                headers={"X-Lyn-Admin": "1", "Sec-Fetch-Site": "cross-site"},
            ).assert_status(403)
            t.get(
                f"{AdminPanel.PREFIX}/api/schema",
                headers={"X-Lyn-Admin": "1", "Host": "evil.example"},
            ).assert_status(403)

            # 4. Schema discovery checks
            schema_res = t.get(f"{AdminPanel.PREFIX}/api/schema", headers={"X-Lyn-Admin": "1"}).assert_ok()
            schema = schema_res.json
            self.assertTrue(schema["ok"])
            self.assertEqual(schema["studioUrl"], "/_lyn/studio")

            by_id = {it["id"]: it for it in schema["items"]}
            self.assertIn("endpoint:GET:/api/kpis", by_id)
            self.assertEqual(by_id["endpoint:GET:/api/kpis"]["type"], "stats")
            self.assertEqual(by_id["endpoint:GET:/api/kpis"]["description"], "Fetch workspace KPI counters.")
            self.assertTrue(by_id["endpoint:GET:/api/kpis"]["autoLoad"])

            self.assertIn("endpoint:GET:/api/users", by_id)
            self.assertEqual(by_id["endpoint:GET:/api/users"]["params"][0]["input"], "select")
            self.assertEqual(by_id["endpoint:GET:/api/users"]["columns"], ["id", "name", "role"])

            self.assertIn("endpoint:GET:/api/admin/reports/summary", by_id)
            self.assertEqual(by_id["endpoint:GET:/api/admin/reports/summary"]["group"], "Reports")
            self.assertEqual(by_id["endpoint:GET:/api/admin/reports/summary"]["type"], "stats")

            self.assertNotIn("endpoint:GET:/api/admin/internal-secret", by_id)
            self.assertNotIn("rpc:public_ping", by_id)

            self.assertIn("rpc:admin_reset_counter", by_id)
            self.assertTrue(by_id["rpc:admin_reset_counter"]["danger"])
            self.assertEqual(by_id["rpc:admin_reset_counter"]["confirm"], "Reset now?")

            self.assertIn("admin_rpc:create_user_admin", by_id)
            create_params = [p["name"] for p in by_id["admin_rpc:create_user_admin"]["params"]]
            self.assertEqual(create_params, ["name", "email", "role"])

            self.assertIn("endpoint:POST:/api/admin/import", by_id)
            self.assertEqual(by_id["endpoint:POST:/api/admin/import"]["type"], "import")
            self.assertTrue(by_id["endpoint:POST:/api/admin/import"]["hasUpload"])
            self.assertEqual(by_id["endpoint:POST:/api/admin/import"]["columns"], ["name", "email", "role"])

            self.assertIn("registered:flush_cache_demo", by_id)

            group_names = [g["name"] for g in schema["groups"]]
            self.assertEqual(group_names[0], "Overview")
            self.assertEqual(group_names[1], "Users")
            self.assertEqual(schema["groups"][1]["icon"], "users")

            # 5. Multipart CSV upload with bool field "false" coerced to False
            csv_res = t.post_multipart(
                "/api/admin/import",
                fields={"dry_run": "false"},
                files={
                    "file": {
                        "filename": "team.csv",
                        "content_type": "text/csv",
                        "content": b"name,email,role\nAda,ada@example.com,admin\nGrace,grace@example.com,member\n",
                    }
                },
            ).assert_ok()
            self.assertEqual(csv_res.json["name"], "team.csv")
            self.assertIs(csv_res.json["dryRun"], False)
            self.assertEqual(csv_res.json["imported"], 2)

            # 6. Admin-only function is NOT callable via public /_lyn/rpc
            t.post_json(
                "/_lyn/rpc",
                {"fn": "create_user_admin", "args": ["Ada", "ada@example.com"]},
                headers={"X-Lyn-Rpc": "1"},
            ).assert_status(404)

            # 7. Invoke via POST /_lyn/admin/api/invoke
            t.get(f"{AdminPanel.PREFIX}/api/invoke", headers={"X-Lyn-Admin": "1"}).assert_status(405)
            t.post_json(
                f"{AdminPanel.PREFIX}/api/invoke",
                {"id": "admin_rpc:nonexistent"},
                headers={"X-Lyn-Admin": "1"},
            ).assert_status(404)

            bad_val = t.post_json(
                f"{AdminPanel.PREFIX}/api/invoke",
                {"id": "admin_rpc:create_user_admin", "args": {"name": "A", "email": "not-an-email"}},
                headers={"X-Lyn-Admin": "1"},
            ).assert_status(422)
            self.assertIn("email", bad_val.json.get("errors", {}))

            ok_inv = t.post_json(
                f"{AdminPanel.PREFIX}/api/invoke",
                {"id": "admin_rpc:create_user_admin", "args": {"name": "Ada Lovelace", "email": "ada@example.com", "role": "admin"}},
                headers={"X-Lyn-Admin": "1"},
            ).assert_ok()
            self.assertEqual(ok_inv.json["result"]["created"], "Ada Lovelace")
            self.assertTrue(ok_inv.json["result"]["hadReq"])

            reg_inv = t.post_json(
                f"{AdminPanel.PREFIX}/api/invoke",
                {"id": "registered:flush_cache_demo", "args": {"prefix": "sessions"}},
                headers={"X-Lyn-Admin": "1"},
            ).assert_ok()
            self.assertEqual(reg_inv.json["result"]["flushed"], "sessions")

    def test_builtin_login_db_auth_dev_picker_and_rate_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = self._build_demo_project(tmp)

            Db.connect(":memory:")
            Db.connection().execute(
                """
                CREATE TABLE users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    email TEXT NOT NULL UNIQUE,
                    password TEXT NOT NULL,
                    role TEXT NOT NULL
                )
                """
            )
            Auth.configure(table="users", id_column="id", password_column="password")
            pw_hash = Auth.hash_password("secret123", iterations=10_000)
            admin_id = Db.table("users").insert({"name": "Maya Admin", "email": "maya@example.com", "password": pw_hash, "role": "admin"})
            member_id = Db.table("users").insert({"name": "Bob Member", "email": "bob@example.com", "password": pw_hash, "role": "member"})

            t = AppTester(App(project).hot())

            # Unauthenticated -> built-in login page WITH localhost quick admin picker (admin ONLY!)
            login_page = t.get(AdminPanel.PREFIX).assert_ok()
            login_page.assert_see('id="admin-login-form"')
            login_page.assert_see("maya@example.com")
            login_page.assert_dont_see("bob@example.com")
            t.get(f"{AdminPanel.PREFIX}/api/schema", headers={"X-Lyn-Admin": "1"}).assert_status(401)

            # Dev quick picker refuses non-admin account ID
            t.post_json(
                f"{AdminPanel.PREFIX}/api/dev-login",
                {"id": member_id},
                headers={"X-Lyn-Admin": "1"},
            ).assert_status(403)

            # Dev quick picker signs in admin account cleanly
            t.post_json(
                f"{AdminPanel.PREFIX}/api/dev-login",
                {"id": admin_id},
                headers={"X-Lyn-Admin": "1"},
            ).assert_ok()
            t.get(f"{AdminPanel.PREFIX}/api/schema", headers={"X-Lyn-Admin": "1"}).assert_ok()

            # Logout clears cookie -> back to 401
            t.post_json(f"{AdminPanel.PREFIX}/api/logout", {}, headers={"X-Lyn-Admin": "1"}).assert_ok()
            t.get(f"{AdminPanel.PREFIX}/api/schema", headers={"X-Lyn-Admin": "1"}).assert_status(401)

            # Standard email/password login
            t.post_json(
                f"{AdminPanel.PREFIX}/api/login",
                {"email": "maya@example.com", "password": "wrong"},
                headers={"X-Lyn-Admin": "1"},
            ).assert_status(401)

            t.post_json(
                f"{AdminPanel.PREFIX}/api/login",
                {"email": "maya@example.com", "password": "secret123"},
                headers={"X-Lyn-Admin": "1"},
            ).assert_ok()
            after_schema = t.get(f"{AdminPanel.PREFIX}/api/schema", headers={"X-Lyn-Admin": "1"}).assert_ok().json
            self.assertTrue(after_schema["loggedIn"])
            self.assertEqual(after_schema["user"]["name"], "Maya Admin")

            # Logout & verify login brute-force rate limit (10 attempts / 60s)
            t.post_json(f"{AdminPanel.PREFIX}/api/logout", {}, headers={"X-Lyn-Admin": "1"}).assert_ok()
            AdminPanel.reset_login_limiter()
            for _ in range(10):
                t.post_json(
                    f"{AdminPanel.PREFIX}/api/login",
                    {"email": "maya@example.com", "password": "wrong"},
                    headers={"X-Lyn-Admin": "1"},
                ).assert_status(401)
            t.post_json(
                f"{AdminPanel.PREFIX}/api/login",
                {"email": "maya@example.com", "password": "wrong"},
                headers={"X-Lyn-Admin": "1"},
            ).assert_status(429)

    def test_production_fail_closed_env_auth_abilities_and_custom_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = self._build_demo_project(tmp)
            os.environ["APP_ENV"] = "production"

            # Unguarded app.admin() refused in production
            with self.assertRaises(LynError):
                App(project).admin()

            # Production with LYN_ADMIN_PASSWORD works and strictly disables dev-login
            os.environ["LYN_ADMIN_USER"] = "ops@acme.io"
            os.environ["LYN_ADMIN_PASSWORD"] = "s3cr3t-ops"
            env_t = AppTester(App(project).admin(title="Ops Admin"))
            env_t.post_json(
                f"{AdminPanel.PREFIX}/api/dev-login",
                {"id": 1},
                headers={"X-Lyn-Admin": "1"},
            ).assert_status(403)
            env_t.post_json(
                f"{AdminPanel.PREFIX}/api/login",
                {"email": "ops@acme.io", "password": "s3cr3t-ops"},
                headers={"X-Lyn-Admin": "1"},
            ).assert_ok()
            env_t.get(f"{AdminPanel.PREFIX}/api/schema", headers={"X-Lyn-Admin": "1"}).assert_ok()
            env_t.post_json(f"{AdminPanel.PREFIX}/api/logout", {}, headers={"X-Lyn-Admin": "1"}).assert_ok()

            os.environ.pop("LYN_ADMIN_USER", None)
            os.environ.pop("LYN_ADMIN_PASSWORD", None)

            # Production with Auth ability + per-item ability filtering + built_in_login=False redirect
            current_user: dict | None = None
            Auth.configure(login_redirect="/signin", current_user_resolver=lambda: current_user)
            Auth.define_gate("admin", lambda u: u is not None and u.get("role") in ("admin", "super"))
            Auth.define_gate("super_admin", lambda u: u is not None and u.get("role") == "super")

            prod_builtin = AppTester(App(project).admin(ability="admin", title="Prod Admin"))
            guest_html = prod_builtin.get(AdminPanel.PREFIX).assert_ok()
            guest_html.assert_see('id="admin-login-form"')
            prod_builtin.get(f"{AdminPanel.PREFIX}/api/schema", headers={"X-Lyn-Admin": "1"}).assert_status(401)

            prod_redirect = AppTester(App(project).admin(ability="admin", built_in_login=False))
            redir = prod_redirect.get(AdminPanel.PREFIX).assert_status(302)
            self.assertEqual(redir.header("location"), "/signin")

            # Regular member -> 403
            current_user = {"id": 2, "name": "Bob", "role": "member"}
            Auth.clear_cache()
            prod_builtin.get(AdminPanel.PREFIX).assert_status(403).assert_see("Access Denied")
            prod_builtin.get(f"{AdminPanel.PREFIX}/api/schema", headers={"X-Lyn-Admin": "1"}).assert_status(403)

            # Admin without super_admin -> allowed in, super_admin item filtered out & blocked on invoke
            current_user = {"id": 1, "name": "Alice", "role": "admin"}
            Auth.clear_cache()
            adm_schema = prod_builtin.get(f"{AdminPanel.PREFIX}/api/schema", headers={"X-Lyn-Admin": "1"}).assert_ok().json
            adm_ids = [it["id"] for it in adm_schema["items"]]
            self.assertNotIn("admin_rpc:create_user_admin", adm_ids)
            prod_builtin.post_json(
                f"{AdminPanel.PREFIX}/api/invoke",
                {"id": "admin_rpc:create_user_admin", "args": {"name": "Test", "email": "t@example.com"}},
                headers={"X-Lyn-Admin": "1"},
            ).assert_status(403)

            # Super admin -> sees super_admin item; Studio URL hidden in production
            current_user = {"id": 99, "name": "Root", "role": "super"}
            Auth.clear_cache()
            sup_schema = prod_builtin.get(f"{AdminPanel.PREFIX}/api/schema", headers={"X-Lyn-Admin": "1"}).assert_ok().json
            sup_ids = [it["id"] for it in sup_schema["items"]]
            self.assertIn("admin_rpc:create_user_admin", sup_ids)
            self.assertIsNone(sup_schema["studioUrl"])

            # Custom authenticate callback
            auth_t = AppTester(App(project).admin(authenticate=lambda u, p, _r: u == "custom" and p == "pass!"))
            auth_t.post_json(
                f"{AdminPanel.PREFIX}/api/login",
                {"email": "custom", "password": "no"},
                headers={"X-Lyn-Admin": "1"},
            ).assert_status(401)
            auth_t.post_json(
                f"{AdminPanel.PREFIX}/api/login",
                {"email": "custom", "password": "pass!"},
                headers={"X-Lyn-Admin": "1"},
            ).assert_ok()
            auth_t.post_json(f"{AdminPanel.PREFIX}/api/logout", {}, headers={"X-Lyn-Admin": "1"}).assert_ok()

            # Custom guard callback
            guard_t = AppTester(App(project).admin(guard=lambda r: r.header("x-admin-token") == "ok"))
            guard_t.get(AdminPanel.PREFIX).assert_status(403)
            guard_t.get(AdminPanel.PREFIX, headers={"X-Admin-Token": "ok"}).assert_ok()

    def test_studio_admin_link_and_taskboard_example_admin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["TASKBOARD_DB_PATH"] = os.path.join(tmp, "tb.sqlite")
            try:
                cfg = Config.load_file(TASKBOARD_DIR)
                cfg.studio = True
                app = App(Project(cfg)).hot()
                t = AppTester(app)

                # Studio topbar includes Admin link
                t.get("/_lyn/studio", headers={"X-Lyn-Studio": "1"}).assert_ok().assert_see('href="/_lyn/admin"')

                # Quick-sign in as Maya Admin on TaskBoard's /_lyn/admin
                login_html = t.get(AdminPanel.PREFIX).assert_ok()
                login_html.assert_see("maya@taskboard.dev")
                login_html.assert_dont_see("noah@taskboard.dev")

                maya = Db.table("users").where("email", "maya@taskboard.dev").first()
                self.assertIsNotNone(maya)
                t.post_json(
                    f"{AdminPanel.PREFIX}/api/dev-login",
                    {"id": maya["id"]},  # type: ignore[index]
                    headers={"X-Lyn-Admin": "1"},
                ).assert_ok()

                schema = t.get(f"{AdminPanel.PREFIX}/api/schema", headers={"X-Lyn-Admin": "1"}).assert_ok().json
                group_names = [g["name"] for g in schema["groups"]]
                for expected in ("Dashboard", "Users & Team", "Tasks & Audit", "Operations"):
                    self.assertIn(expected, group_names)

                item_ids = {it["id"] for it in schema["items"]}
                self.assertIn("endpoint:GET:/api/admin/kpis", item_ids)
                self.assertIn("endpoint:POST:/api/admin/users/import", item_ids)
                self.assertIn("endpoint:POST:/api/admin/tasks/import", item_ids)
                self.assertIn("admin_rpc:create_admin_member", item_ids)
                self.assertIn("registered:ping_workspace", item_ids)

                # Exercise TaskBoard CSV import (dry_run=True)
                tb_csv = t.post_multipart(
                    "/api/admin/tasks/import",
                    fields={"dry_run": "true"},
                    files={
                        "file": {
                            "filename": "tasks.csv",
                            "content_type": "text/csv",
                            "content": b"title,priority,column\nShip Admin Docs,high,todo\nAudit RBAC,medium,doing\n",
                        }
                    },
                ).assert_ok()
                self.assertIs(tb_csv.json["dryRun"], True)
                self.assertEqual(tb_csv.json["imported"], 2)

                # Verify RBAC state in TaskBoard has seeded roles, groups, and discovered permissions
                rbac = t.get(f"{AdminPanel.PREFIX}/api/rbac", headers={"X-Lyn-Admin": "1"}).assert_ok().json
                self.assertTrue(rbac["dbAvailable"])
                self.assertGreaterEqual(len(rbac["roles"]), 4)
                self.assertGreaterEqual(len(rbac["groups"]), 3)
                perm_keys = {p["key"] for p in rbac["permissions"]}
                self.assertIn("board.manage", perm_keys)
                self.assertIn("tasks.export", perm_keys)
                self.assertIn("tasks.view", perm_keys)
            finally:
                os.environ.pop("TASKBOARD_DB_PATH", None)


if __name__ == "__main__":
    unittest.main()
