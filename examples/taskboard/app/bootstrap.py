"""TaskBoard's start: SQLite demo users, Admin groups, and Granular RBAC seed. It runs once, when the app loads; what
pages import is in taskboard_store.py (importing this file from a page would run it a second time)."""

from __future__ import annotations

import os

from taskboard_store import utc_now

from lyn.admin import Admin
from lyn.auth import Auth
from lyn.db import Db
from lyn.permissions import Permissions


def _seed_taskboard_database() -> None:
    db_path = os.environ.get("TASKBOARD_DB_PATH") or os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "database", "app.sqlite"
    )
    os.makedirs(os.path.dirname(db_path), exist_ok=True)

    if not Db.has_connection():
        Db.connect(db_path)

    if not Db.has_table("users"):
        Db.connection().execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                email TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'member',
                created_at TEXT NOT NULL
            )
            """
        )

    Auth.configure(table="users", id_column="id", password_column="password_hash")
    Auth.define_gate("admin", lambda u: u is not None and str((u.get("role") if isinstance(u, dict) else getattr(u, "role", ""))).lower() in ("admin", "super", "superadmin", "owner"))
    Auth.define_gate("manage_board", lambda u: u is not None and str((u.get("role") if isinstance(u, dict) else getattr(u, "role", ""))).lower() in ("admin", "lead"))

    if Db.table("users").count() == 0:
        demo_pw = Auth.hash_password("password123", iterations=10_000)
        now = utc_now()
        for name, email, role in [
            ("Maya Admin", "maya@taskboard.dev", "admin"),
            ("Liam Lead", "liam@taskboard.dev", "lead"),
            ("Ava Member", "ava@taskboard.dev", "member"),
            ("Noah Viewer", "noah@taskboard.dev", "viewer"),
        ]:
            Db.table("users").insert(
                {
                    "name": name,
                    "email": email,
                    "password_hash": demo_pw,
                    "role": role,
                    "created_at": now,
                }
            )

    Permissions.ensure_tables()
    Permissions.define("tasks.export", "Export Tasks Data", "Tasks", "Export workspace tasks as JSON or CSV")
    Permissions.define("board.manage", "Manage Board Settings", "Board", "Access admin board controls and bulk actions")
    Permissions.define("users.manage", "Manage Team Accounts", "Users", "Create and import team member accounts")

    if not Permissions.list_roles():
        admin_role = Permissions.create_role(
            "Administrator",
            "admin",
            "Full unrestricted access to all workspace features and admin endpoints",
            ["*"],
            is_system=True,
        )
        lead_role = Permissions.create_role(
            "Team Lead",
            "lead",
            "Manage board settings, create/delete tasks, export data, and manage accounts",
            ["tasks.view", "tasks.create", "tasks.delete", "tasks.export", "board.manage", "users.manage"],
        )
        member_role = Permissions.create_role(
            "Workspace Member",
            "member",
            "View and create tasks and export task snapshots",
            ["tasks.view", "tasks.create", "tasks.export"],
        )
        Permissions.create_role(
            "Read-Only Viewer",
            "viewer",
            "Browse the task board without write or export permissions",
            ["tasks.view"],
        )

        if not Permissions.list_user_groups():
            by_role: dict[str, list[str]] = {"admin": [], "lead": [], "member": []}
            for u in Db.table("users").order_by("id", "asc").get():
                r = str(u.get("role") or "member").lower()
                if r in by_role:
                    by_role[r].append(str(u["id"]))
            Permissions.create_user_group(
                "Workspace Admins",
                "workspace_admins",
                "Administrators with full wildcard access",
                [int(admin_role["id"])],
                by_role["admin"],
            )
            Permissions.create_user_group(
                "Engineering Leads",
                "engineering_leads",
                "Tech leads managing boards, tasks, and imports",
                [int(lead_role["id"])],
                by_role["lead"],
            )
            Permissions.create_user_group(
                "Product & QA Team",
                "product_qa",
                "Contributors shipping and reviewing tasks",
                [int(member_role["id"])],
                by_role["member"],
            )


# Configure group tabs for `/_lyn/admin` (SVG icon keys only)
Admin.group("Dashboard", icon="dashboard", order=1, description="Live workspace health, KPIs, and column distribution")
Admin.group("Users & Team", icon="users", order=2, description="Browse members, create accounts, and bulk import CSV")
Admin.group("Tasks & Audit", icon="tasks", order=3, description="Inspect board tasks, bulk import CSV, and browse audit events")
Admin.group("Operations", icon="settings", order=4, description="Board maintenance and workspace operational commands")

Admin.register(
    id="ping_workspace",
    handler=lambda note="ok": {"status": "ok", "note": note, "checkedAt": utc_now()},
    group="Operations",
    type=Admin.ACTION,
    title="Workspace Health Ping",
    description="Programmatic Admin.register() check callable only from /_lyn/admin.",
    order=2,
    submit_label="Run Ping",
)

_seed_taskboard_database()
