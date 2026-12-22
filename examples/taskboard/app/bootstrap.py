"""TaskBoard store, SQLite demo users, Admin groups, and Granular RBAC seed."""

from __future__ import annotations

import csv
import io
import os
import threading
from datetime import datetime, timezone
from typing import Any

from lyn.admin import Admin
from lyn.auth import Auth
from lyn.db import Db
from lyn.permissions import Permissions
from lyn.runtime.live_hub import Live


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


class TaskBoardStore:
    _lock = threading.Lock()
    _seq = 4
    _tasks: list[dict[str, Any]] = [
        {"id": 1, "title": "Build Python AST JSX compiler for .lynpy", "column": "done", "priority": "high", "attachments": []},
        {"id": 2, "title": "Wire WSGI, ASGI, FastAPI, Flask & Django adapters", "column": "doing", "priority": "high", "attachments": []},
        {"id": 3, "title": "Drag cards across columns with zero custom JS", "column": "todo", "priority": "medium", "attachments": []},
        {"id": 4, "title": "Test multipart uploads with live progress bar", "column": "todo", "priority": "low", "attachments": []},
    ]
    _audit: list[dict[str, Any]] = [
        {"id": 1, "timestamp": "2026-01-15 09:00:00", "actor": "Maya Admin", "action": "seed", "status": "ok", "message": "Initialized Python TaskBoard workspace"},
        {"id": 2, "timestamp": "2026-01-15 09:12:00", "actor": "Liam Lead", "action": "move", "status": "done", "message": "Moved task #1 to done"},
    ]
    _audit_seq = 2

    @classmethod
    def _record_audit(cls, actor: str, action: str, message: str, status: str = "ok") -> None:
        cls._audit_seq += 1
        cls._audit.insert(
            0,
            {
                "id": cls._audit_seq,
                "timestamp": _utc_now(),
                "actor": actor,
                "action": action,
                "status": status,
                "message": message,
            },
        )
        cls._audit = cls._audit[:200]

    @classmethod
    def all(cls) -> list[dict[str, Any]]:
        with cls._lock:
            return [dict(t) for t in cls._tasks]

    @classmethod
    def create(cls, title: str, priority: str = "medium", column: str = "todo") -> list[dict[str, Any]]:
        col = column if column in ("todo", "doing", "done") else "todo"
        prio = priority if priority in ("low", "medium", "high") else "medium"
        with cls._lock:
            cls._seq += 1
            item = {"id": cls._seq, "title": title, "column": col, "priority": prio, "attachments": []}
            cls._tasks.append(item)
            cls._record_audit("Workspace", "create", f"Created task #{cls._seq}: {title}")
            Live.notify("tasks", {"action": "create", "id": cls._seq})
            return [dict(t) for t in cls._tasks]

    @classmethod
    def move(cls, task_id: int, column: str) -> list[dict[str, Any]]:
        with cls._lock:
            for t in cls._tasks:
                if t["id"] == int(task_id):
                    t["column"] = column
                    cls._record_audit("Workspace", "move", f"Moved task #{task_id} to {column}")
                    break
            Live.notify("tasks", {"action": "move", "id": int(task_id), "column": column})
            return [dict(t) for t in cls._tasks]

    @classmethod
    def delete(cls, task_id: int) -> list[dict[str, Any]]:
        with cls._lock:
            cls._tasks = [t for t in cls._tasks if t["id"] != int(task_id)]
            cls._record_audit("Workspace", "delete", f"Deleted task #{task_id}", status="warning")
            Live.notify("tasks", {"action": "delete", "id": int(task_id)})
            return [dict(t) for t in cls._tasks]

    @classmethod
    def attach(cls, task_id: int, meta: dict[str, Any]) -> dict[str, Any] | None:
        with cls._lock:
            for t in cls._tasks:
                if t["id"] == int(task_id):
                    t["attachments"].append(meta)
                    cls._record_audit("Workspace", "attach", f"Attached file to task #{task_id}")
                    Live.notify("tasks", {"action": "attach", "id": int(task_id)})
                    return dict(t)
            return None

    @classmethod
    def clear_done(cls) -> dict[str, Any]:
        with cls._lock:
            before = len(cls._tasks)
            cls._tasks = [t for t in cls._tasks if t["column"] != "done"]
            removed = before - len(cls._tasks)
            cls._record_audit("Admin", "clear_done", f"Cleared {removed} completed task(s)", status="ok")
            Live.notify("tasks", {"action": "clear_done", "removed": removed})
            return {"removed": removed, "remaining": len(cls._tasks)}

    @classmethod
    def audit_log(cls, limit: int = 50) -> list[dict[str, Any]]:
        with cls._lock:
            lim = max(1, min(200, int(limit)))
            return [dict(a) for a in cls._audit[:lim]]

    @classmethod
    def stats(cls) -> dict[str, Any]:
        with cls._lock:
            total = len(cls._tasks)
            done = sum(1 for t in cls._tasks if t["column"] == "done")
            open_tasks = total - done
            high = sum(1 for t in cls._tasks if t["priority"] == "high")
        users_count = Db.table("users").count() if Db.has_connection() and Db.has_table("users") else 0
        roles_count = len(Permissions.list_roles()) if Db.has_connection() else 0
        groups_count = len(Permissions.list_user_groups()) if Db.has_connection() else 0
        return {
            "healthy": True,
            "totalTasks": total,
            "openTasks": open_tasks,
            "doneTasks": done,
            "highPriority": high,
            "users": users_count,
            "roles": roles_count,
            "userGroups": groups_count,
        }

    @classmethod
    def column_breakdown(cls) -> list[dict[str, Any]]:
        with cls._lock:
            todo = sum(1 for t in cls._tasks if t["column"] == "todo")
            doing = sum(1 for t in cls._tasks if t["column"] == "doing")
            done = sum(1 for t in cls._tasks if t["column"] == "done")
        return [
            {"label": "To Do", "value": todo, "color": "#60a5fa"},
            {"label": "In Progress", "value": doing, "color": "#f59e0b"},
            {"label": "Done", "value": done, "color": "#34d399"},
        ]

    @classmethod
    def import_tasks_csv(cls, csv_text: str, dry_run: bool = False) -> dict[str, Any]:
        reader = csv.DictReader(io.StringIO(csv_text.lstrip("\ufeff")))
        imported = 0
        skipped = 0
        errors: list[str] = []
        total_rows = 0
        created: list[dict[str, Any]] = []
        for idx, row in enumerate(reader, start=2):
            total_rows += 1
            norm = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
            title = norm.get("title", "")
            priority = norm.get("priority", "medium").lower() or "medium"
            column = norm.get("column", "todo").lower() or "todo"
            if len(title) < 2:
                skipped += 1
                errors.append(f"Row {idx}: title must be at least 2 characters")
                continue
            if priority not in ("low", "medium", "high"):
                skipped += 1
                errors.append(f"Row {idx}: invalid priority '{priority}'")
                continue
            if column not in ("todo", "doing", "done"):
                skipped += 1
                errors.append(f"Row {idx}: invalid column '{column}'")
                continue
            imported += 1
            if not dry_run:
                cls.create(title, priority, column)
                created.append({"title": title, "priority": priority, "column": column})
        return {
            "dryRun": bool(dry_run),
            "totalRows": total_rows,
            "imported": imported,
            "skipped": skipped,
            "created": created,
            "errors": errors,
        }


Live.channel("tasks", lambda _user=None: True)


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
        now = _utc_now()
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
    handler=lambda note="ok": {"status": "ok", "note": note, "checkedAt": _utc_now()},
    group="Operations",
    type=Admin.ACTION,
    title="Workspace Health Ping",
    description="Programmatic Admin.register() check callable only from /_lyn/admin.",
    order=2,
    submit_label="Run Ping",
)

_seed_taskboard_database()
