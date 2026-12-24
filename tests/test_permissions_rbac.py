"""Comprehensive tests for Granular RBAC Permission Objects, JSX guards, JS runtime, and Admin RBAC APIs."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest

from lyn import (
    Admin,
    AdminPanel,
    App,
    AppTester,
    Auth,
    Config,
    Db,
    Permissions,
    Project,
    isAllowed,
    is_allowed,
)
from lyn.runtime.browser_runtime import BrowserRuntime


class PermissionsRbacTest(unittest.TestCase):
    def setUp(self) -> None:
        Db.reset()
        Auth.reset()
        Admin.reset()
        Permissions.reset()
        AdminPanel.reset_login_limiter()
        Auth.set_secret("rbac-test-secret")

    def tearDown(self) -> None:
        Db.reset()
        Auth.reset()
        Admin.reset()
        Permissions.reset()
        AdminPanel.reset_login_limiter()

    def test_wildcard_or_matching_and_global_helpers(self) -> None:
        self.assertTrue(Permissions.matches("*", "anything.here"))
        self.assertTrue(Permissions.matches("tasks.*", "tasks.delete"))
        self.assertFalse(Permissions.matches("tasks.*", "users.delete"))
        self.assertTrue(Permissions.matches("billing:*", "billing:export"))

        Permissions.grant(["tasks.edit", "billing.*"])
        self.assertTrue(is_allowed("tasks.edit"))
        self.assertTrue(isAllowed("tasks.edit"))
        self.assertTrue(isAllowed("tasks.delete|tasks.edit"))
        self.assertTrue(is_allowed("billing.invoices"))
        self.assertFalse(isAllowed("users.delete"))
        self.assertTrue(Permissions.allowed_all(["tasks.edit", "billing.pdf"]))
        self.assertFalse(Permissions.allowed_all(["tasks.edit", "users.delete"]))
        Permissions.grant(None)

    def test_which_tables_are_there(self) -> None:
        with self.assertNoLogs("lyn", "WARNING"):
            self.assertFalse(Permissions.has_tables())  # without a database: that is no mistake
        db = Db.connect(":memory:")
        for table in (Permissions.TABLE_ROLES, Permissions.TABLE_ROLE_PERMISSIONS):
            self.assertFalse(Permissions.has_tables())
            db.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY)")
        self.assertTrue(Permissions.has_tables())
        self.assertEqual(Permissions._that_exist(Permissions.TABLE_GROUPS, [1]), [])
        Permissions.ensure_tables()  # (only those two were there)
        self.assertTrue(Db.has_table(Permissions.TABLE_GROUPS))

    def test_browser_js_is_allowed_in_node(self) -> None:
        js_bundle = BrowserRuntime.py_bundle_for(["is_allowed"])
        self.assertIn("is_allowed(", js_bundle)
        self.assertIn("lynPermissions(", js_bundle)

        node_script = (
            "const window = globalThis;\n"
            "window.__lyn_permissions = ['tasks.*', 'billing.view'];\n"
            "const __pe = { php: {}, py: {} };\n"
            + js_bundle
            + "\n"
            "const out = [\n"
            "  __pe.py.is_allowed('tasks.delete'),\n"
            "  __pe.py.is_allowed('billing.view'),\n"
            "  __pe.py.is_allowed('users.delete'),\n"
            "  __pe.py.is_allowed('users.delete|billing.view'),\n"
            "];\n"
            "console.log(JSON.stringify(out));\n"
        )
        proc = subprocess.run(["node", "-e", node_script], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, f"Node failed: {proc.stderr}")
        self.assertEqual(proc.stdout.strip(), "[true,true,false,true]")

    def test_full_rbac_pipeline_ssr_client_endpoints_discovery_and_admin_api(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pages_dir = os.path.join(tmp, "ui", "pages")
            comp_dir = os.path.join(tmp, "ui", "components")
            api_dir = os.path.join(tmp, "ui", "api")
            os.makedirs(pages_dir, exist_ok=True)
            os.makedirs(comp_dir, exist_ok=True)
            os.makedirs(api_dir, exist_ok=True)

            # 1. Setup SQLite DB with users + RBAC tables
            Db.connect(":memory:")
            Db.connection().execute(
                """
                CREATE TABLE users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    email TEXT NOT NULL UNIQUE,
                    password TEXT NOT NULL,
                    role TEXT NOT NULL DEFAULT 'member'
                )
                """
            )
            Auth.configure(table="users", id_column="id", password_column="password")
            pw = Auth.hash_password("secret", iterations=10_000)
            alice_id = Db.table("users").insert({"name": "Alice Admin", "email": "alice@example.com", "password": pw, "role": "admin"})
            bob_id = Db.table("users").insert({"name": "Bob Engineer", "email": "bob@example.com", "password": pw, "role": "member"})
            carol_id = Db.table("users").insert({"name": "Carol Viewer", "email": "carol@example.com", "password": pw, "role": "viewer"})

            Permissions.ensure_tables()

            # 2. Seed Roles + User Groups
            Permissions.create_role("Administrator", "admin", "Full wildcard access", ["*"])
            triage_role = Permissions.create_role("Task Triage", "task_triage", "Manage and delete tasks", ["tasks.create", "tasks.delete", "board.manage"])
            billing_role = Permissions.create_role("Billing Auditor", "billing_auditor", "View billing & export", ["billing.view", "tasks.export", "ops.purge"])
            viewer_role = Permissions.create_role("Viewer", "viewer", "Read-only", ["analytics.view"])

            Permissions.create_user_group("Triage Squad", "triage_squad", "Handles bugs and board config", [triage_role["id"]], [bob_id])
            Permissions.create_user_group("Finance Ops", "finance_ops", "Audits billing & exports", [billing_role["id"]], [bob_id])
            Permissions.create_user_group("Guests", "guests", "Read only", [viewer_role["id"]], [carol_id])

            bob = Db.table("users").where("id", bob_id).first()
            carol = Db.table("users").where("id", carol_id).first()
            alice = Db.table("users").where("id", alice_id).first()

            # Effective union across multiple groups
            self.assertTrue(Permissions.allowed("tasks.delete", bob))
            self.assertTrue(Permissions.allowed("billing.view", bob))
            self.assertFalse(Permissions.allowed("analytics.view", bob))
            self.assertTrue(Permissions.allowed("analytics.view", carol))
            self.assertFalse(Permissions.allowed("tasks.delete", carol))
            self.assertTrue(Permissions.allowed("anything.at.all", alice))

            # Auth.can() delegates to Permissions.allowed() seamlessly
            current_user: dict | None = bob
            Auth.configure(table="users", id_column="id", password_column="password", current_user_resolver=lambda: current_user)
            self.assertTrue(Auth.can("tasks.delete"))
            self.assertFalse(Auth.can("analytics.view"))

            # inspect_user()
            inspected = Permissions.inspect_user(bob_id)
            self.assertEqual(len(inspected["groups"]), 2)
            self.assertEqual(len(inspected["roles"]), 2)
            self.assertIn("tasks.delete", inspected["permissions"])
            self.assertIn("billing.view", inspected["permissions"])

            # 3. Write real .lynpy components, page & endpoint using ALL 4 syntax forms
            with open(os.path.join(comp_dir, "secret_widget.lynpy"), "w", encoding="utf-8") as fh:
                fh.write(
                    '''
@permission("billing.view", label="View Billing Summary", group="Billing", fallback='<p class="denied">Billing locked</p>')
def BillingBox():
    return <section class="billing-box">Invoice #1042</section>


def AnalyticsChip():
    return <span class="analytics-chip">Analytics Ready</span>
'''
                )

            with open(os.path.join(pages_dir, "index.lynpy"), "w", encoding="utf-8") as fh:
                fh.write(
                    '''
def Index():
    can_board = isAllowed("board.manage")
    opened = state(False)

    return (
        <main>
            <div permission="tasks.delete" class="delete-wrap">Delete Permitted</div>
            <AnalyticsChip permission="analytics.view" />
            <BillingBox />
            {<span class="board-mgr">Board Manager</span> if can_board else None}
            {<span class="export-ok">Export Allowed</span> if is_allowed("tasks.export") else <span class="export-no">No Export</span>}
            <button onClick={lambda: (opened := not opened)}>Toggle</button>
            {<div permission="tasks.create" class="reactive-perm">Reactive Create</div> if opened else None}
        </main>
    )
'''
                )

            with open(os.path.join(api_dir, "ops.lynpy"), "w", encoding="utf-8") as fh:
                fh.write(
                    '''
@permission("ops.purge", label="Purge Old Records", group="Operations")
@route("/api/ops/purge", method="POST")
def purge_old():
    return {"purged": True}
'''
                )

            Permissions.define("reports.schedule", "Schedule Reports", "Reports", "Create recurring PDF schedules")

            with open(os.path.join(tmp, "lyn.json"), "w", encoding="utf-8") as fh:
                json.dump({"sources": ["ui"], "pages": "ui/pages", "cache": ".lyn-cache", "navigation": "spa"}, fh)

            project = Project.from_config(tmp)
            self.assertEqual(project.check(), [])

            app = App(project).hot()
            t = AppTester(app)

            # 4. SSR rendering for Bob
            current_user = bob
            Auth.clear_cache()
            bob_html = t.get("/").assert_ok().body
            self.assertIn("Delete Permitted", bob_html)
            self.assertNotIn('permission="tasks.delete"', bob_html)
            self.assertIn("Invoice #1042", bob_html)
            self.assertIn("Board Manager", bob_html)
            self.assertIn("Export Allowed", bob_html)
            self.assertNotIn("Analytics Ready", bob_html)
            self.assertIn('name="lyn-permissions"', bob_html)
            self.assertIn("__pe.py.is_allowed", bob_html)

            # SSR rendering for Carol
            current_user = carol
            Auth.clear_cache()
            carol_html = t.get("/").assert_ok().body
            self.assertNotIn("Delete Permitted", carol_html)
            self.assertIn("Analytics Ready", carol_html)
            self.assertIn("Billing locked", carol_html)
            self.assertNotIn("Invoice #1042", carol_html)
            self.assertNotIn("Board Manager", carol_html)
            self.assertIn("No Export", carol_html)

            # 5. @permission HTTP endpoint enforcement (401 guest, 403 Carol, 200 Bob)
            current_user = None
            Auth.clear_cache()
            t.post_json("/api/ops/purge", {}).assert_status(401)

            current_user = carol
            Auth.clear_cache()
            t.post_json("/api/ops/purge", {}).assert_status(403)

            current_user = bob
            Auth.clear_cache()
            t.post_json("/api/ops/purge", {}).assert_ok().assert_json_path("purged", True)

            # 6. Static Discovery across all 4 syntax forms + Permissions.define()
            discovered = Permissions.discover_in_project(project)
            by_key = {p["key"]: p for p in discovered}
            self.assertIn("tasks.delete", by_key)
            self.assertIn("tasks.create", by_key)
            self.assertIn("analytics.view", by_key)
            self.assertIn("billing.view", by_key)
            self.assertEqual(by_key["billing.view"]["label"], "View Billing Summary")
            self.assertIn("board.manage", by_key)
            self.assertIn("tasks.export", by_key)
            self.assertIn("ops.purge", by_key)
            self.assertIn("reports.schedule", by_key)

            # 7. `/_lyn/admin/api/rbac*` CRUD & Inspector
            current_user = None
            Auth.clear_cache()
            t.get(f"{AdminPanel.PREFIX}/api/rbac", headers={"X-Lyn-Admin": "1"}).assert_status(401)

            t.post_json(
                f"{AdminPanel.PREFIX}/api/login",
                {"email": "alice@example.com", "password": "secret"},
                headers={"X-Lyn-Admin": "1"},
            ).assert_ok()

            # Reject missing X-Lyn-Admin
            t.get(f"{AdminPanel.PREFIX}/api/rbac").assert_status(403)

            rbac_state = t.get(f"{AdminPanel.PREFIX}/api/rbac", headers={"X-Lyn-Admin": "1"}).assert_ok().json
            self.assertTrue(rbac_state["ok"])
            self.assertTrue(rbac_state["dbAvailable"])
            self.assertGreaterEqual(len(rbac_state["permissions"]), 8)
            self.assertEqual(len(rbac_state["roles"]), 4)
            self.assertEqual(len(rbac_state["groups"]), 3)

            # Create custom permission object
            t.post_json(
                f"{AdminPanel.PREFIX}/api/rbac/permissions",
                {"key": "audit.download", "label": "Download Audit Logs", "category": "Audit"},
                headers={"X-Lyn-Admin": "1"},
            ).assert_ok()

            # Create new role with granular permissions
            role_res = t.post_json(
                f"{AdminPanel.PREFIX}/api/rbac/roles",
                {
                    "name": "Compliance Auditor",
                    "description": "Read-only audit access",
                    "permissions": ["audit.download", "tasks.export"],
                },
                headers={"X-Lyn-Admin": "1"},
            ).assert_ok()
            new_role = role_res.json["role"]
            self.assertEqual(new_role["slug"], "compliance_auditor")
            self.assertEqual(new_role["permissionCount"], 2)

            # Create new user group assigned that role + Carol
            grp_res = t.post_json(
                f"{AdminPanel.PREFIX}/api/rbac/groups",
                {
                    "name": "External Auditors",
                    "roleIds": [int(new_role["id"])],
                    "memberIds": [str(carol_id)],
                },
                headers={"X-Lyn-Admin": "1"},
            ).assert_ok()
            new_group = grp_res.json["group"]

            # Carol NOW holds audit.download & tasks.export via External Auditors group!
            insp = t.get(
                f"{AdminPanel.PREFIX}/api/rbac/inspect?userId={carol_id}&check=audit.download",
                headers={"X-Lyn-Admin": "1"},
            ).assert_ok().json
            self.assertTrue(insp["check"]["allowed"])

            # Verify live page immediately reflects newly assigned group role permission for Carol
            t.clear_cookies()
            current_user = carol
            Auth.clear_cache()
            carol_after = t.get("/").assert_ok().body
            self.assertIn("Export Allowed", carol_after)

            # Sign back in as Alice and clean up via DELETE endpoints
            current_user = None
            Auth.clear_cache()
            t.post_json(
                f"{AdminPanel.PREFIX}/api/login",
                {"email": "alice@example.com", "password": "secret"},
                headers={"X-Lyn-Admin": "1"},
            ).assert_ok()

            t.delete_json(
                f"{AdminPanel.PREFIX}/api/rbac/groups",
                {"id": int(new_group["id"])},
                headers={"X-Lyn-Admin": "1"},
            ).assert_ok()
            t.delete_json(
                f"{AdminPanel.PREFIX}/api/rbac/roles",
                {"id": int(new_role["id"])},
                headers={"X-Lyn-Admin": "1"},
            ).assert_ok()
            t.delete_json(
                f"{AdminPanel.PREFIX}/api/rbac/permissions",
                {"key": "audit.download"},
                headers={"X-Lyn-Admin": "1"},
            ).assert_ok()

            # Admin HTML contains Access Control tab, renderer, auto-select fix, and RBAC Docs guide
            admin_html = t.get(AdminPanel.PREFIX).assert_ok().body
            self.assertIn('data-tab="rbac"', admin_html)
            self.assertIn("function renderRbacView(", admin_html)
            docs = t.get(f"{AdminPanel.PREFIX}/api/docs", headers={"X-Lyn-Admin": "1"}).assert_ok().json
            rbac_doc = next(sec for sec in docs["sections"] if sec["id"] == "rbac")
            self.assertIn("Permissions & RBAC", rbac_doc["label"])
            self.assertIn("is_allowed(", rbac_doc["html"])
            self.assertIn("rbacSelectedRoleId = newId;", admin_html)


if __name__ == "__main__":
    unittest.main()
