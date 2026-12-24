"""ShiftGrid Hospital Roster SQLite3 data store (Python stdlib only)."""

from __future__ import annotations

import os
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any

from lyn.errors import RpcError

# The project folder (this file is in app/)
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DAYS: list[dict[str, Any]] = [
    {"index": 0, "short": "Mon", "label": "Monday"},
    {"index": 1, "short": "Tue", "label": "Tuesday"},
    {"index": 2, "short": "Wed", "label": "Wednesday"},
    {"index": 3, "short": "Thu", "label": "Thursday"},
    {"index": 4, "short": "Fri", "label": "Friday"},
    {"index": 5, "short": "Sat", "label": "Saturday"},
    {"index": 6, "short": "Sun", "label": "Sunday"},
]


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _compute_hours(start_time: str, end_time: str) -> float:
    try:
        sh, sm = [int(p) for p in str(start_time).strip().split(":", 1)]
        eh, em = [int(p) for p in str(end_time).strip().split(":", 1)]
    except Exception as exc:
        raise RpcError("Start and end times must use HH:MM format", 422) from exc
    if not (0 <= sh <= 23 and 0 <= sm <= 59 and 0 <= eh <= 23 and 0 <= em <= 59):
        raise RpcError("Invalid clock time provided", 422)
    start_mins = sh * 60 + sm
    end_mins = eh * 60 + em
    if end_mins <= start_mins:
        end_mins += 24 * 60
    diff = end_mins - start_mins
    if diff < 60 or diff > 16 * 60:
        raise RpcError("Shift length must be between 1 and 16 hours", 422)
    return round(diff / 60.0, 1)


class RosterStore:
    _lock = threading.RLock()
    _initialized_path: str | None = None

    @classmethod
    def db_path(cls) -> str:
        env_path = os.environ.get("ROSTER_DB_PATH")
        if env_path:
            return os.path.abspath(env_path)
        return os.path.join(BASE_DIR, "database", "roster.sqlite")

    @classmethod
    def _connect(cls) -> sqlite3.Connection:
        path = cls.db_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        conn = sqlite3.connect(path, timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @classmethod
    def init_db(cls) -> None:
        with cls._lock:
            path = cls.db_path()
            if cls._initialized_path == path and os.path.isfile(path):
                return
            conn = cls._connect()
            try:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS departments (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        code TEXT NOT NULL UNIQUE,
                        name TEXT NOT NULL,
                        color TEXT NOT NULL,
                        min_daily_staff INTEGER NOT NULL DEFAULT 2
                    );

                    CREATE TABLE IF NOT EXISTS staff (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        name TEXT NOT NULL,
                        email TEXT NOT NULL UNIQUE,
                        role TEXT NOT NULL,
                        title TEXT NOT NULL,
                        department_id INTEGER NOT NULL REFERENCES departments(id),
                        max_hours_week INTEGER NOT NULL DEFAULT 40,
                        skills TEXT NOT NULL DEFAULT '',
                        active INTEGER NOT NULL DEFAULT 1
                    );

                    CREATE TABLE IF NOT EXISTS shifts (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        staff_id INTEGER REFERENCES staff(id) ON DELETE SET NULL,
                        department_id INTEGER NOT NULL REFERENCES departments(id),
                        day_index INTEGER NOT NULL CHECK(day_index >= 0 AND day_index <= 6),
                        start_time TEXT NOT NULL,
                        end_time TEXT NOT NULL,
                        hours REAL NOT NULL,
                        shift_type TEXT NOT NULL DEFAULT 'day',
                        status TEXT NOT NULL DEFAULT 'published',
                        notes TEXT NOT NULL DEFAULT ''
                    );

                    CREATE TABLE IF NOT EXISTS requests (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        kind TEXT NOT NULL CHECK(kind IN ('swap', 'time_off')),
                        staff_id INTEGER NOT NULL REFERENCES staff(id),
                        target_staff_id INTEGER REFERENCES staff(id),
                        shift_id INTEGER REFERENCES shifts(id) ON DELETE SET NULL,
                        day_label TEXT NOT NULL,
                        department_code TEXT NOT NULL,
                        reason TEXT NOT NULL,
                        status TEXT NOT NULL DEFAULT 'pending',
                        reviewed_by TEXT,
                        created_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS app_state (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL
                    );
                    """
                )
                dept_count = conn.execute("SELECT COUNT(*) FROM departments").fetchone()[0]
                if dept_count == 0:
                    cls._seed(conn)
                conn.commit()
                cls._initialized_path = path
            finally:
                conn.close()

    @classmethod
    def _seed(cls, conn: sqlite3.Connection) -> None:
        depts = [
            ("ER", "Emergency", "#ef4444", 3),
            ("ICU", "Intensive Care", "#6366f1", 2),
            ("PEDS", "Pediatrics", "#10b981", 2),
            ("SURG", "Surgery", "#f59e0b", 2),
        ]
        conn.executemany(
            "INSERT INTO departments (code, name, color, min_daily_staff) VALUES (?, ?, ?, ?)",
            depts,
        )
        dept_id = {
            row["code"]: row["id"]
            for row in conn.execute("SELECT id, code FROM departments").fetchall()
        }

        staff_rows = [
            ("Dr. Hannah Reyes", "hannah.reyes@shiftgrid.med", "manager", "Charge Manager", dept_id["ER"], 40, "ACLS,Trauma,Triage"),
            ("Marcus Chen", "marcus.chen@shiftgrid.med", "lead", "ICU Charge RN", dept_id["ICU"], 40, "CCRN,Ventilator,ECMO"),
            ("Priya Patel", "priya.patel@shiftgrid.med", "staff", "Emergency RN", dept_id["ER"], 40, "Triage,PALS,IV"),
            ("Daniel Brooks", "daniel.brooks@shiftgrid.med", "staff", "Critical Care RN", dept_id["ICU"], 40, "CCRN,Hemodynamics"),
            ("Dr. Elena Morales", "elena.morales@shiftgrid.med", "lead", "Pediatric Lead", dept_id["PEDS"], 40, "PALS,NICU,Pediatrics"),
            ("Chloe Kim", "chloe.kim@shiftgrid.med", "staff", "Pediatric RN", dept_id["PEDS"], 40, "PALS,Family Care"),
            ("Dr. Samuel Okafor", "samuel.okafor@shiftgrid.med", "lead", "Surgical Lead", dept_id["SURG"], 40, "ATLS,OR Lead,Peri-Op"),
            ("Tessa Alvarez", "tessa.alvarez@shiftgrid.med", "staff", "Operating Room RN", dept_id["SURG"], 40, "CNOR,Sterile Tech"),
        ]
        conn.executemany(
            """
            INSERT INTO staff (name, email, role, title, department_id, max_hours_week, skills)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            staff_rows,
        )
        staff_by_email = {
            row["email"]: row["id"]
            for row in conn.execute("SELECT id, email FROM staff").fetchall()
        }

        hannah = staff_by_email["hannah.reyes@shiftgrid.med"]
        marcus = staff_by_email["marcus.chen@shiftgrid.med"]
        priya = staff_by_email["priya.patel@shiftgrid.med"]
        daniel = staff_by_email["daniel.brooks@shiftgrid.med"]
        elena = staff_by_email["elena.morales@shiftgrid.med"]
        chloe = staff_by_email["chloe.kim@shiftgrid.med"]
        samuel = staff_by_email["samuel.okafor@shiftgrid.med"]
        tessa = staff_by_email["tessa.alvarez@shiftgrid.med"]

        # Deliberately give Marcus (48h) and Elena (44h) >40h to demonstrate live Overtime compliance badges
        shifts = [
            # ER
            (hannah, dept_id["ER"], 0, "07:00", "15:00", 8.0, "day", "published", "Trauma Lead"),
            (hannah, dept_id["ER"], 1, "07:00", "15:00", 8.0, "day", "published", "Triage Oversight"),
            (hannah, dept_id["ER"], 3, "07:00", "15:00", 8.0, "day", "published", "ER Floor"),
            (hannah, dept_id["ER"], 4, "07:00", "15:00", 8.0, "day", "published", "Handover Lead"),
            (priya, dept_id["ER"], 0, "15:00", "23:00", 8.0, "evening", "published", "Fast Track"),
            (priya, dept_id["ER"], 2, "07:00", "19:00", 12.0, "day", "published", "Bay 1-4"),
            (priya, dept_id["ER"], 4, "15:00", "23:00", 8.0, "evening", "published", "Intake"),
            (priya, dept_id["ER"], 5, "07:00", "15:00", 8.0, "day", "published", "Weekend ER"),
            # ICU (Marcus = 48h overtime!)
            (marcus, dept_id["ICU"], 0, "07:00", "19:00", 12.0, "day", "published", "Ventilator Pod A"),
            (marcus, dept_id["ICU"], 1, "07:00", "19:00", 12.0, "day", "published", "ECMO Coverage"),
            (marcus, dept_id["ICU"], 3, "07:00", "19:00", 12.0, "day", "published", "ICU Charge"),
            (marcus, dept_id["ICU"], 5, "07:00", "19:00", 12.0, "day", "published", "Weekend ICU"),
            (daniel, dept_id["ICU"], 1, "19:00", "07:00", 12.0, "night", "published", "Night Pod B"),
            (daniel, dept_id["ICU"], 2, "19:00", "07:00", 12.0, "night", "published", "Night Pod B"),
            (daniel, dept_id["ICU"], 4, "19:00", "07:00", 12.0, "night", "published", "Night Float"),
            # Pediatrics (Elena = 44h overtime!)
            (elena, dept_id["PEDS"], 0, "08:00", "18:00", 10.0, "day", "published", "Peds Ward"),
            (elena, dept_id["PEDS"], 1, "08:00", "18:00", 10.0, "day", "published", "NICU Consult"),
            (elena, dept_id["PEDS"], 2, "08:00", "18:00", 10.0, "day", "published", "Peds Clinic"),
            (elena, dept_id["PEDS"], 4, "08:00", "16:00", 8.0, "day", "published", "Rounds"),
            (elena, dept_id["PEDS"], 6, "08:00", "14:00", 6.0, "day", "published", "Sunday Rounds"),
            (chloe, dept_id["PEDS"], 1, "07:00", "15:00", 8.0, "day", "published", "Inpatient Peds"),
            (chloe, dept_id["PEDS"], 3, "07:00", "19:00", 12.0, "day", "published", "Peds Bay"),
            (chloe, dept_id["PEDS"], 5, "07:00", "15:00", 8.0, "day", "published", "Weekend Peds"),
            # Surgery
            (samuel, dept_id["SURG"], 0, "06:30", "16:30", 10.0, "day", "published", "OR Suite 2"),
            (samuel, dept_id["SURG"], 2, "06:30", "16:30", 10.0, "day", "published", "Ortho Block"),
            (samuel, dept_id["SURG"], 3, "06:30", "14:30", 8.0, "day", "published", "Pre-Op Review"),
            (samuel, dept_id["SURG"], 4, "06:30", "14:30", 8.0, "day", "published", "OR Suite 1"),
            (tessa, dept_id["SURG"], 0, "07:00", "15:00", 8.0, "day", "published", "Scrub Lead"),
            (tessa, dept_id["SURG"], 2, "07:00", "15:00", 8.0, "day", "published", "OR Suite 2"),
            (tessa, dept_id["SURG"], 4, "07:00", "15:00", 8.0, "day", "published", "Post-Op PACU"),
            (tessa, dept_id["SURG"], 6, "07:00", "15:00", 8.0, "day", "published", "On-Call OR"),
            # Open Shifts ready to claim!
            (None, dept_id["ER"], 2, "19:00", "07:00", 12.0, "night", "open", "ER Night Surge"),
            (None, dept_id["ICU"], 6, "07:00", "19:00", 12.0, "day", "open", "ICU Sunday Coverage"),
            (None, dept_id["PEDS"], 4, "15:00", "23:00", 8.0, "evening", "open", "Evening Peds Triage"),
            (None, dept_id["SURG"], 1, "06:30", "14:30", 8.0, "day", "open", "OR Suite 3 Scrub"),
        ]
        conn.executemany(
            """
            INSERT INTO shifts (staff_id, department_id, day_index, start_time, end_time, hours, shift_type, status, notes)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            shifts,
        )

        # Grab two assigned shifts to attach swap requests to
        priya_fri = conn.execute(
            "SELECT id FROM shifts WHERE staff_id = ? AND day_index = 4 LIMIT 1", (priya,)
        ).fetchone()
        marcus_sat = conn.execute(
            "SELECT id FROM shifts WHERE staff_id = ? AND day_index = 5 LIMIT 1", (marcus,)
        ).fetchone()

        now = _utc_now()
        requests = [
            (
                "swap",
                marcus,
                daniel,
                marcus_sat["id"] if marcus_sat else None,
                "Sat · 07:00-19:00",
                "ICU",
                "Currently at 48h this week; Daniel agreed to cover Saturday ICU pod to reduce overtime.",
                "pending",
                None,
                now,
            ),
            (
                "swap",
                priya,
                hannah,
                priya_fri["id"] if priya_fri else None,
                "Fri · 15:00-23:00",
                "ER",
                "Attending ACLS recertification workshop Friday evening.",
                "pending",
                None,
                now,
            ),
            (
                "time_off",
                chloe,
                None,
                None,
                "Sun · Full Day PTO",
                "PEDS",
                "Family travel request submitted two weeks in advance.",
                "pending",
                None,
                now,
            ),
            (
                "time_off",
                tessa,
                None,
                None,
                "Thu · Continuing Ed",
                "SURG",
                "Annual sterile processing & perioperative compliance seminar.",
                "approved",
                "Dr. Hannah Reyes",
                now,
            ),
        ]
        conn.executemany(
            """
            INSERT INTO requests (kind, staff_id, target_staff_id, shift_id, day_label, department_code, reason, status, reviewed_by, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            requests,
        )

        conn.execute("INSERT OR REPLACE INTO app_state (key, value) VALUES ('active_staff_id', ?)", (str(hannah),))
        conn.execute("INSERT OR REPLACE INTO app_state (key, value) VALUES ('theme', 'light')")

    @classmethod
    def _state_get(cls, conn: sqlite3.Connection, key: str, default: str) -> str:
        row = conn.execute("SELECT value FROM app_state WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row else default

    @classmethod
    def _active_user_row(cls, conn: sqlite3.Connection) -> dict[str, Any]:
        raw_id = cls._state_get(conn, "active_staff_id", "1")
        row = conn.execute(
            """
            SELECT s.*, d.code AS dept_code, d.name AS dept_name, d.color AS dept_color
            FROM staff s
            JOIN departments d ON d.id = s.department_id
            WHERE s.id = ?
            """,
            (int(raw_id) if raw_id.isdigit() else 1,),
        ).fetchone()
        if row is None:
            row = conn.execute(
                """
                SELECT s.*, d.code AS dept_code, d.name AS dept_name, d.color AS dept_color
                FROM staff s
                JOIN departments d ON d.id = s.department_id
                ORDER BY s.id ASC LIMIT 1
                """
            ).fetchone()
        return dict(row) if row is not None else {}

    @classmethod
    def get_theme(cls) -> str:
        cls.init_db()
        conn = cls._connect()
        try:
            return cls._state_get(conn, "theme", "light")
        finally:
            conn.close()

    @classmethod
    def set_theme(cls, theme: str) -> str:
        cls.init_db()
        val = "dark" if str(theme).strip().lower() == "dark" else "light"
        with cls._lock:
            conn = cls._connect()
            try:
                conn.execute("INSERT OR REPLACE INTO app_state (key, value) VALUES ('theme', ?)", (val,))
                conn.commit()
                return val
            finally:
                conn.close()

    @classmethod
    def get_active_user(cls) -> dict[str, Any]:
        cls.init_db()
        conn = cls._connect()
        try:
            return cls._active_user_row(conn)
        finally:
            conn.close()

    @classmethod
    def role_options(cls) -> list[dict[str, Any]]:
        cls.init_db()
        conn = cls._connect()
        try:
            rows = conn.execute(
                """
                SELECT s.id, s.name, s.role, s.title, d.code AS dept_code, d.color AS dept_color
                FROM staff s
                JOIN departments d ON d.id = s.department_id
                ORDER BY CASE s.role WHEN 'manager' THEN 1 WHEN 'lead' THEN 2 ELSE 3 END, s.id ASC
                LIMIT 4
                """
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    @classmethod
    def switch_role(cls, staff_id: int) -> dict[str, Any]:
        cls.init_db()
        with cls._lock:
            conn = cls._connect()
            try:
                exists = conn.execute("SELECT id FROM staff WHERE id = ?", (int(staff_id),)).fetchone()
                if exists is None:
                    raise RpcError("Staff member not found", 404)
                conn.execute(
                    "INSERT OR REPLACE INTO app_state (key, value) VALUES ('active_staff_id', ?)",
                    (str(int(staff_id)),),
                )
                conn.commit()
                return cls._active_user_row(conn)
            finally:
                conn.close()

    @classmethod
    def pending_count(cls) -> int:
        cls.init_db()
        conn = cls._connect()
        try:
            return int(conn.execute("SELECT COUNT(*) FROM requests WHERE status = 'pending'").fetchone()[0])
        finally:
            conn.close()

    @classmethod
    def schedule_snapshot(cls) -> dict[str, Any]:
        cls.init_db()
        conn = cls._connect()
        try:
            depts = [dict(r) for r in conn.execute("SELECT * FROM departments ORDER BY id ASC").fetchall()]
            staff_rows = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT s.*, d.code AS dept_code, d.name AS dept_name, d.color AS dept_color
                    FROM staff s
                    JOIN departments d ON d.id = s.department_id
                    ORDER BY d.id ASC, s.id ASC
                    """
                ).fetchall()
            ]
            shift_rows = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT sh.*, d.code AS dept_code, d.name AS dept_name, d.color AS dept_color
                    FROM shifts sh
                    JOIN departments d ON d.id = sh.department_id
                    ORDER BY sh.day_index ASC, sh.start_time ASC, sh.id ASC
                    """
                ).fetchall()
            ]

            open_by_day: dict[str, list[dict[str, Any]]] = {str(d["index"]): [] for d in DAYS}
            staff_map: dict[int, dict[str, Any]] = {}
            for st in staff_rows:
                st["week_hours"] = 0.0
                st["overtime_hours"] = 0.0
                st["is_overtime"] = False
                st["util_pct"] = 0
                st["shift_count"] = 0
                st["shifts_by_day"] = {str(d["index"]): [] for d in DAYS}
                staff_map[int(st["id"])] = st

            assigned_count = 0
            open_count = 0
            total_hours = 0.0
            for sh in shift_rows:
                day_key = str(sh["day_index"])
                if sh["staff_id"] is None:
                    open_count += 1
                    open_by_day[day_key].append(sh)
                else:
                    assigned_count += 1
                    total_hours += float(sh["hours"])
                    owner = staff_map.get(int(sh["staff_id"]))
                    if owner is not None:
                        owner["shifts_by_day"][day_key].append(sh)
                        owner["week_hours"] = round(owner["week_hours"] + float(sh["hours"]), 1)
                        owner["shift_count"] += 1

            overtime_staff = 0
            for st in staff_rows:
                cap = max(1, int(st["max_hours_week"] or 40))
                ot = round(max(0.0, st["week_hours"] - 40.0), 1)
                st["overtime_hours"] = ot
                st["is_overtime"] = st["week_hours"] > 40.0
                st["util_pct"] = int(round((st["week_hours"] / cap) * 100))
                if st["is_overtime"]:
                    overtime_staff += 1

            pending = int(conn.execute("SELECT COUNT(*) FROM requests WHERE status = 'pending'").fetchone()[0])
            active_user = cls._active_user_row(conn)

            return {
                "days": [dict(d) for d in DAYS],
                "departments": depts,
                "staff": staff_rows,
                "open_by_day": open_by_day,
                "summary": {
                    "assigned_shifts": assigned_count,
                    "open_shifts": open_count,
                    "total_hours": round(total_hours, 1),
                    "overtime_staff": overtime_staff,
                },
                "pending_count": pending,
                "active_user": active_user,
            }
        finally:
            conn.close()

    @classmethod
    def claim_open_shift(cls, shift_id: int) -> dict[str, Any]:
        cls.init_db()
        with cls._lock:
            conn = cls._connect()
            try:
                user = cls._active_user_row(conn)
                row = conn.execute("SELECT * FROM shifts WHERE id = ?", (int(shift_id),)).fetchone()
                if row is None:
                    raise RpcError("Shift not found", 404)
                if row["staff_id"] is not None:
                    raise RpcError("Shift has already been claimed", 409)
                conn.execute(
                    "UPDATE shifts SET staff_id = ?, status = 'published' WHERE id = ?",
                    (int(user["id"]), int(shift_id)),
                )
                conn.commit()
            finally:
                conn.close()
        return cls.schedule_snapshot()

    @classmethod
    def add_shift(
        cls,
        staff_id: int,
        department_id: int,
        day_index: int,
        start_time: str,
        end_time: str,
        shift_type: str = "day",
        notes: str = "",
    ) -> dict[str, Any]:
        cls.init_db()
        day = int(day_index)
        if day < 0 or day > 6:
            raise RpcError("Day must be between Monday (0) and Sunday (6)", 422)
        hours = _compute_hours(start_time, end_time)
        stype = str(shift_type).strip().lower()
        if stype not in ("day", "evening", "night"):
            stype = "day"
        clean_notes = str(notes or "").strip()[:80]
        owner_id = int(staff_id) if int(staff_id) > 0 else None
        status = "published" if owner_id is not None else "open"

        with cls._lock:
            conn = cls._connect()
            try:
                dept = conn.execute("SELECT id FROM departments WHERE id = ?", (int(department_id),)).fetchone()
                if dept is None:
                    raise RpcError("Invalid department selected", 422)
                if owner_id is not None:
                    st = conn.execute("SELECT id FROM staff WHERE id = ?", (owner_id,)).fetchone()
                    if st is None:
                        raise RpcError("Selected clinician does not exist", 422)
                conn.execute(
                    """
                    INSERT INTO shifts (staff_id, department_id, day_index, start_time, end_time, hours, shift_type, status, notes)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (owner_id, int(department_id), day, start_time.strip(), end_time.strip(), hours, stype, status, clean_notes),
                )
                conn.commit()
            finally:
                conn.close()
        return cls.schedule_snapshot()

    @classmethod
    def unassign_shift(cls, shift_id: int) -> dict[str, Any]:
        cls.init_db()
        with cls._lock:
            conn = cls._connect()
            try:
                row = conn.execute("SELECT id FROM shifts WHERE id = ?", (int(shift_id),)).fetchone()
                if row is None:
                    raise RpcError("Shift not found", 404)
                conn.execute(
                    "UPDATE shifts SET staff_id = NULL, status = 'open' WHERE id = ?",
                    (int(shift_id),),
                )
                conn.commit()
            finally:
                conn.close()
        return cls.schedule_snapshot()

    @classmethod
    def delete_shift(cls, shift_id: int) -> dict[str, Any]:
        cls.init_db()
        with cls._lock:
            conn = cls._connect()
            try:
                cur = conn.execute("DELETE FROM shifts WHERE id = ?", (int(shift_id),))
                if cur.rowcount == 0:
                    raise RpcError("Shift not found", 404)
                conn.commit()
            finally:
                conn.close()
        return cls.schedule_snapshot()

    @classmethod
    def requests_snapshot(cls) -> dict[str, Any]:
        cls.init_db()
        conn = cls._connect()
        try:
            rows = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT r.*,
                           req_s.name AS requester_name,
                           req_s.title AS requester_title,
                           tgt_s.name AS target_name,
                           d.color AS dept_color
                    FROM requests r
                    JOIN staff req_s ON req_s.id = r.staff_id
                    LEFT JOIN staff tgt_s ON tgt_s.id = r.target_staff_id
                    LEFT JOIN departments d ON d.code = r.department_code
                    ORDER BY CASE r.status WHEN 'pending' THEN 0 ELSE 1 END, r.id DESC
                    """
                ).fetchall()
            ]
            staff_list = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT s.id, s.name, s.title, d.code AS dept_code
                    FROM staff s
                    JOIN departments d ON d.id = s.department_id
                    ORDER BY s.name ASC
                    """
                ).fetchall()
            ]
            depts = [dict(r) for r in conn.execute("SELECT * FROM departments ORDER BY id ASC").fetchall()]
            pending = sum(1 for r in rows if r["status"] == "pending")
            return {
                "requests": rows,
                "pending_count": pending,
                "staff": staff_list,
                "departments": depts,
                "active_user": cls._active_user_row(conn),
            }
        finally:
            conn.close()

    @classmethod
    def review_request(cls, request_id: int, decision: str) -> dict[str, Any]:
        cls.init_db()
        clean_dec = str(decision).strip().lower()
        if clean_dec not in ("approved", "rejected"):
            raise RpcError("Decision must be 'approved' or 'rejected'", 422)
        with cls._lock:
            conn = cls._connect()
            try:
                actor = cls._active_user_row(conn)
                if actor.get("role") not in ("manager", "lead"):
                    raise RpcError("Only Managers or Department Leads can approve or reject requests", 403)
                req = conn.execute("SELECT * FROM requests WHERE id = ?", (int(request_id),)).fetchone()
                if req is None:
                    raise RpcError("Request not found", 404)
                if req["status"] != "pending":
                    raise RpcError("Request has already been reviewed", 409)
                conn.execute(
                    "UPDATE requests SET status = ?, reviewed_by = ? WHERE id = ?",
                    (clean_dec, actor["name"], int(request_id)),
                )
                if clean_dec == "approved" and req["kind"] == "swap" and req["shift_id"]:
                    if req["target_staff_id"]:
                        conn.execute(
                            "UPDATE shifts SET staff_id = ?, status = 'published' WHERE id = ?",
                            (int(req["target_staff_id"]), int(req["shift_id"])),
                        )
                    else:
                        conn.execute(
                            "UPDATE shifts SET staff_id = NULL, status = 'open' WHERE id = ?",
                            (int(req["shift_id"]),),
                        )
                conn.commit()
            finally:
                conn.close()
        return cls.requests_snapshot()

    @classmethod
    def create_request(
        cls,
        kind: str,
        day_label: str,
        department_code: str,
        target_staff_id: int,
        reason: str,
    ) -> dict[str, Any]:
        cls.init_db()
        clean_kind = str(kind).strip().lower()
        if clean_kind not in ("swap", "time_off"):
            raise RpcError("Request type must be 'swap' or 'time_off'", 422)
        clean_day = str(day_label or "").strip()[:48]
        clean_reason = str(reason or "").strip()[:200]
        if len(clean_day) < 3:
            raise RpcError("Please specify a shift day or date window", 422)
        if len(clean_reason) < 4:
            raise RpcError("Please include a brief reason (at least 4 characters)", 422)

        with cls._lock:
            conn = cls._connect()
            try:
                actor = cls._active_user_row(conn)
                dept_code = str(department_code or actor.get("dept_code") or "ER").upper()
                tgt = int(target_staff_id) if clean_kind == "swap" and int(target_staff_id) > 0 else None
                conn.execute(
                    """
                    INSERT INTO requests (kind, staff_id, target_staff_id, shift_id, day_label, department_code, reason, status, reviewed_by, created_at)
                    VALUES (?, ?, ?, NULL, ?, ?, ?, 'pending', NULL, ?)
                    """,
                    (clean_kind, int(actor["id"]), tgt, clean_day, dept_code, clean_reason, _utc_now()),
                )
                conn.commit()
            finally:
                conn.close()
        return cls.requests_snapshot()

    @classmethod
    def staff_snapshot(cls) -> dict[str, Any]:
        sched = cls.schedule_snapshot()
        staff_list: list[dict[str, Any]] = []
        dept_hours: dict[str, float] = {}
        dept_counts: dict[str, int] = {}
        for st in sched["staff"]:
            item = dict(st)
            item.pop("shifts_by_day", None)
            item["skill_list"] = [s.strip() for s in str(item.get("skills") or "").split(",") if s.strip()]
            staff_list.append(item)
            code = item["dept_code"]
            dept_hours[code] = round(dept_hours.get(code, 0.0) + float(item["week_hours"]), 1)
            dept_counts[code] = dept_counts.get(code, 0) + 1

        depts = []
        for d in sched["departments"]:
            dc = dict(d)
            dc["staff_count"] = dept_counts.get(dc["code"], 0)
            dc["total_hours"] = dept_hours.get(dc["code"], 0.0)
            depts.append(dc)

        ot_count = sum(1 for s in staff_list if s["is_overtime"])
        compliant_count = len(staff_list) - ot_count
        avg_hours = round(sum(s["week_hours"] for s in staff_list) / max(1, len(staff_list)), 1)

        return {
            "staff": staff_list,
            "departments": depts,
            "summary": {
                "total_staff": len(staff_list),
                "overtime_count": ot_count,
                "compliant_count": compliant_count,
                "avg_hours": avg_hours,
            },
            "active_user": sched["active_user"],
        }
