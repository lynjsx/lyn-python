"""BayaniCoop Member Portal SQLite3 data store (Python stdlib only)."""

from __future__ import annotations

import os
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any

from lyn.errors import RpcError

# The project folder (this file is in app/)
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

LOAN_PRODUCTS: list[dict[str, Any]] = [
    {
        "code": "regular",
        "name": "Regular Salary Loan",
        "monthly_rate": 0.01,
        "rate_label": "1.00% / mo",
        "max_amount": 150000.0,
    },
    {
        "code": "emergency",
        "name": "Calamity / Emergency Loan",
        "monthly_rate": 0.0075,
        "rate_label": "0.75% / mo",
        "max_amount": 50000.0,
    },
    {
        "code": "livelihood",
        "name": "Livelihood & Appliance Loan",
        "monthly_rate": 0.0125,
        "rate_label": "1.25% / mo",
        "max_amount": 100000.0,
    },
]

LOAN_PRODUCT_MAP: dict[str, dict[str, Any]] = {p["code"]: p for p in LOAN_PRODUCTS}


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _calc_monthly_payment(principal: float, term_months: int, monthly_rate: float) -> float:
    total = float(principal) * (1.0 + float(monthly_rate) * int(term_months))
    return round(total / max(1, int(term_months)), 2)


class CoopStore:
    _lock = threading.RLock()
    _initialized_path: str | None = None

    @classmethod
    def db_path(cls) -> str:
        env_path = os.environ.get("COOP_DB_PATH")
        if env_path:
            return os.path.abspath(env_path)
        return os.path.join(BASE_DIR, "database", "coop.sqlite")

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
                    CREATE TABLE IF NOT EXISTS members (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        member_code TEXT NOT NULL UNIQUE,
                        name TEXT NOT NULL,
                        email TEXT NOT NULL UNIQUE,
                        role TEXT NOT NULL,
                        role_label TEXT NOT NULL,
                        department TEXT NOT NULL,
                        is_officer INTEGER NOT NULL DEFAULT 0,
                        share_capital REAL NOT NULL DEFAULT 0,
                        savings_balance REAL NOT NULL DEFAULT 0,
                        dividend_rate REAL NOT NULL DEFAULT 0.085,
                        joined_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS ledger (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        member_id INTEGER NOT NULL REFERENCES members(id),
                        reference TEXT NOT NULL,
                        account_type TEXT NOT NULL,
                        tx_type TEXT NOT NULL,
                        amount REAL NOT NULL,
                        balance_after REAL NOT NULL,
                        note TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS loans (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        loan_number TEXT NOT NULL UNIQUE,
                        member_id INTEGER NOT NULL REFERENCES members(id),
                        product_code TEXT NOT NULL,
                        product_name TEXT NOT NULL,
                        principal REAL NOT NULL,
                        term_months INTEGER NOT NULL,
                        monthly_rate REAL NOT NULL,
                        monthly_payment REAL NOT NULL,
                        remaining_balance REAL NOT NULL,
                        co_maker_id INTEGER NOT NULL REFERENCES members(id),
                        purpose TEXT NOT NULL,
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
                count = conn.execute("SELECT COUNT(*) FROM members").fetchone()[0]
                if count == 0:
                    cls._seed(conn)
                conn.commit()
                cls._initialized_path = path
            finally:
                conn.close()

    @classmethod
    def _seed(cls, conn: sqlite3.Connection) -> None:
        members = [
            ("BC-1001", "Elena Reyes", "elena@coop.local", "chair", "Board Chair", "Governance", 1, 85000.0, 42500.0, 0.085, "2022-01-15"),
            ("BC-1002", "Marco Santos", "marco@coop.local", "loan_officer", "Loan Officer", "Credit & Loans", 1, 52000.0, 28400.0, 0.085, "2022-06-10"),
            ("BC-1003", "Carla Mendoza", "carla@coop.local", "member", "Regular Member", "Operations", 0, 34000.0, 19750.0, 0.085, "2023-03-22"),
            ("BC-1004", "David Villanueva", "david@coop.local", "treasurer", "Treasurer", "Treasury", 1, 68000.0, 51200.0, 0.085, "2022-02-04"),
        ]
        conn.executemany(
            """
            INSERT INTO members (member_code, name, email, role, role_label, department, is_officer, share_capital, savings_balance, dividend_rate, joined_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            members,
        )
        by_email = {
            row["email"]: row["id"]
            for row in conn.execute("SELECT id, email FROM members").fetchall()
        }
        elena = by_email["elena@coop.local"]
        marco = by_email["marco@coop.local"]
        carla = by_email["carla@coop.local"]
        david = by_email["david@coop.local"]

        ledger_rows = [
            (elena, "TX-2601", "Share Capital", "deposit", 5000.0, 85000.0, "Monthly CBU contribution", "2026-11-15 09:30 UTC"),
            (elena, "TX-2602", "Savings", "deposit", 8500.0, 44500.0, "Payroll savings allotment", "2026-11-28 14:15 UTC"),
            (elena, "TX-2603", "Savings", "withdrawal", -2000.0, 42500.0, "ATM counter withdrawal", "2026-12-05 11:00 UTC"),
            (elena, "TX-2604", "Loan", "payment", -2800.0, 18500.0, "Monthly amortization for LN-2026-001", "2026-12-10 10:20 UTC"),
            (marco, "TX-2605", "Share Capital", "deposit", 4000.0, 52000.0, "Quarterly share build-up", "2026-11-20 08:45 UTC"),
            (marco, "TX-2606", "Savings", "deposit", 6400.0, 28400.0, "Regular savings deposit", "2026-12-04 16:05 UTC"),
            (carla, "TX-2607", "Share Capital", "deposit", 2500.0, 34000.0, "Monthly CBU payroll deduction", "2026-11-25 09:00 UTC"),
            (carla, "TX-2608", "Savings", "deposit", 3750.0, 19750.0, "Holiday savings deposit", "2026-12-07 13:40 UTC"),
            (david, "TX-2609", "Share Capital", "deposit", 6000.0, 68000.0, "Share capital top-up", "2026-11-18 10:15 UTC"),
            (david, "TX-2610", "Savings", "deposit", 9200.0, 51200.0, "Treasury member deposit", "2026-12-08 15:10 UTC"),
        ]
        conn.executemany(
            """
            INSERT INTO ledger (member_id, reference, account_type, tx_type, amount, balance_after, note, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ledger_rows,
        )

        loans = [
            (
                "LN-2026-001",
                elena,
                "regular",
                "Regular Salary Loan",
                30000.0,
                12,
                0.01,
                _calc_monthly_payment(30000.0, 12, 0.01),
                18500.0,
                david,
                "Home solar panel upgrade",
                "active",
                "Marco Santos",
                "2026-07-02 09:00 UTC",
            ),
            (
                "LN-2026-002",
                carla,
                "emergency",
                "Calamity / Emergency Loan",
                15000.0,
                6,
                0.0075,
                _calc_monthly_payment(15000.0, 6, 0.0075),
                10200.0,
                marco,
                "Typhoon roof repair assistance",
                "active",
                "Elena Reyes",
                "2026-09-14 14:20 UTC",
            ),
            (
                "LN-2026-003",
                carla,
                "livelihood",
                "Livelihood & Appliance Loan",
                25000.0,
                12,
                0.0125,
                _calc_monthly_payment(25000.0, 12, 0.0125),
                25000.0,
                elena,
                "Commercial freezer for neighborhood catering",
                "pending",
                None,
                "2026-12-12 09:45 UTC",
            ),
            (
                "LN-2026-004",
                marco,
                "regular",
                "Regular Salary Loan",
                40000.0,
                18,
                0.01,
                _calc_monthly_payment(40000.0, 18, 0.01),
                40000.0,
                david,
                "Tuition assistance & semester fees",
                "pending",
                None,
                "2026-12-14 11:30 UTC",
            ),
            (
                "LN-2026-005",
                david,
                "regular",
                "Regular Salary Loan",
                20000.0,
                12,
                0.01,
                _calc_monthly_payment(20000.0, 12, 0.01),
                0.0,
                elena,
                "Clinic equipment purchase (paid in full)",
                "paid",
                "Elena Reyes",
                "2025-11-10 08:00 UTC",
            ),
        ]
        conn.executemany(
            """
            INSERT INTO loans (loan_number, member_id, product_code, product_name, principal, term_months, monthly_rate, monthly_payment, remaining_balance, co_maker_id, purpose, status, reviewed_by, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            loans,
        )

        # Elena Reyes is auto-active on first visit so visitors immediately experience the live portal
        conn.execute("INSERT OR REPLACE INTO app_state (key, value) VALUES ('active_member_id', ?)", (str(elena),))
        conn.execute("INSERT OR REPLACE INTO app_state (key, value) VALUES ('theme', 'light')")

    @classmethod
    def _state_get(cls, conn: sqlite3.Connection, key: str, default: str) -> str:
        row = conn.execute("SELECT value FROM app_state WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row else default

    @classmethod
    def _active_member_row(cls, conn: sqlite3.Connection) -> dict[str, Any]:
        raw_id = cls._state_get(conn, "active_member_id", "1")
        row = conn.execute(
            "SELECT * FROM members WHERE id = ?",
            (int(raw_id) if raw_id.isdigit() else 1,),
        ).fetchone()
        if row is None:
            row = conn.execute("SELECT * FROM members ORDER BY id ASC LIMIT 1").fetchone()
        return cls._enrich_member(dict(row)) if row is not None else {}

    @classmethod
    def _enrich_member(cls, m: dict[str, Any]) -> dict[str, Any]:
        cbu = float(m.get("share_capital") or 0.0)
        sav = float(m.get("savings_balance") or 0.0)
        rate = float(m.get("dividend_rate") or 0.085)
        m["is_officer"] = bool(m.get("is_officer"))
        m["estimated_dividend"] = round(cbu * rate + sav * 0.025, 2)
        m["total_equity"] = round(cbu + sav, 2)
        return m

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
    def get_active_member(cls) -> dict[str, Any]:
        cls.init_db()
        conn = cls._connect()
        try:
            return cls._active_member_row(conn)
        finally:
            conn.close()

    @classmethod
    def list_members(cls) -> list[dict[str, Any]]:
        cls.init_db()
        conn = cls._connect()
        try:
            rows = conn.execute("SELECT * FROM members ORDER BY id ASC").fetchall()
            return [cls._enrich_member(dict(r)) for r in rows]
        finally:
            conn.close()

    @classmethod
    def pending_approvals_count(cls) -> int:
        cls.init_db()
        conn = cls._connect()
        try:
            return int(conn.execute("SELECT COUNT(*) FROM loans WHERE status = 'pending'").fetchone()[0])
        finally:
            conn.close()

    @classmethod
    def switch_persona(cls, member_id: int) -> dict[str, Any]:
        cls.init_db()
        with cls._lock:
            conn = cls._connect()
            try:
                row = conn.execute("SELECT id FROM members WHERE id = ?", (int(member_id),)).fetchone()
                if row is None:
                    raise RpcError("Demo member persona not found", 404)
                conn.execute(
                    "INSERT OR REPLACE INTO app_state (key, value) VALUES ('active_member_id', ?)",
                    (str(int(member_id)),),
                )
                conn.commit()
            finally:
                conn.close()
        return cls.dashboard_snapshot()

    @classmethod
    def dashboard_snapshot(cls) -> dict[str, Any]:
        cls.init_db()
        conn = cls._connect()
        try:
            member = cls._active_member_row(conn)
            mid = int(member["id"])
            my_loans = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT l.*, cm.name AS co_maker_name
                    FROM loans l
                    JOIN members cm ON cm.id = l.co_maker_id
                    WHERE l.member_id = ?
                    ORDER BY l.id DESC
                    """,
                    (mid,),
                ).fetchall()
            ]
            active_loans = [l for l in my_loans if l["status"] == "active"]
            active_loan_balance = round(sum(float(l["remaining_balance"]) for l in active_loans), 2)
            recent_ledger = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM ledger WHERE member_id = ? ORDER BY id DESC LIMIT 8",
                    (mid,),
                ).fetchall()
            ]
            pending_count = int(conn.execute("SELECT COUNT(*) FROM loans WHERE status = 'pending'").fetchone()[0])
            personas = [
                cls._enrich_member(dict(r))
                for r in conn.execute("SELECT * FROM members ORDER BY id ASC").fetchall()
            ]
            return {
                "member": member,
                "active_loans_count": len(active_loans),
                "active_loan_balance": active_loan_balance,
                "my_loans": my_loans,
                "recent_ledger": recent_ledger,
                "pending_approvals": pending_count,
                "personas": personas,
            }
        finally:
            conn.close()

    @classmethod
    def savings_snapshot(cls) -> dict[str, Any]:
        cls.init_db()
        conn = cls._connect()
        try:
            member = cls._active_member_row(conn)
            ledger_rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM ledger WHERE member_id = ? ORDER BY id DESC LIMIT 20",
                    (int(member["id"]),),
                ).fetchall()
            ]
            return {"member": member, "ledger": ledger_rows}
        finally:
            conn.close()

    @classmethod
    def record_savings_tx(cls, account_type: str, tx_type: str, amount: float, note: str) -> dict[str, Any]:
        cls.init_db()
        acct = "Share Capital" if str(account_type).strip().lower() in ("cbu", "share capital", "share_capital") else "Savings"
        kind = str(tx_type).strip().lower()
        if kind not in ("deposit", "withdrawal"):
            raise RpcError("Transaction type must be deposit or withdrawal", 422)
        try:
            amt = round(float(amount), 2)
        except (TypeError, ValueError) as exc:
            raise RpcError("Amount must be a valid number", 422) from exc
        if amt <= 0 or amt > 500000:
            raise RpcError("Amount must be between PHP 1 and PHP 500,000", 422)
        if acct == "Share Capital" and kind == "withdrawal":
            raise RpcError("Share Capital (CBU) is locked equity; choose Regular Savings for withdrawals", 422)
        clean_note = str(note or "").strip()[:120] or (f"{acct} {kind}")

        with cls._lock:
            conn = cls._connect()
            try:
                member = cls._active_member_row(conn)
                mid = int(member["id"])
                if acct == "Savings":
                    cur_bal = float(member["savings_balance"])
                    if kind == "withdrawal" and amt > cur_bal:
                        raise RpcError(f"Insufficient Savings balance (available: PHP {cur_bal:,.2f})", 422)
                    new_bal = round(cur_bal + amt if kind == "deposit" else cur_bal - amt, 2)
                    conn.execute("UPDATE members SET savings_balance = ? WHERE id = ?", (new_bal, mid))
                else:
                    cur_bal = float(member["share_capital"])
                    new_bal = round(cur_bal + amt, 2)
                    conn.execute("UPDATE members SET share_capital = ? WHERE id = ?", (new_bal, mid))

                seq = int(conn.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM ledger").fetchone()[0])
                ref = f"TX-{2600 + seq}"
                signed_amt = amt if kind == "deposit" else -amt
                conn.execute(
                    """
                    INSERT INTO ledger (member_id, reference, account_type, tx_type, amount, balance_after, note, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (mid, ref, acct, kind, signed_amt, new_bal, clean_note, _utc_now()),
                )
                conn.commit()
            finally:
                conn.close()
        return cls.savings_snapshot()

    @classmethod
    def loans_snapshot(cls) -> dict[str, Any]:
        cls.init_db()
        conn = cls._connect()
        try:
            member = cls._active_member_row(conn)
            mid = int(member["id"])
            my_loans = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT l.*, cm.name AS co_maker_name
                    FROM loans l
                    JOIN members cm ON cm.id = l.co_maker_id
                    WHERE l.member_id = ?
                    ORDER BY l.id DESC
                    """,
                    (mid,),
                ).fetchall()
            ]
            co_makers = [
                dict(r)
                for r in conn.execute(
                    "SELECT id, member_code, name, role_label, share_capital FROM members WHERE id != ? ORDER BY name ASC",
                    (mid,),
                ).fetchall()
            ]
            pending_count = int(conn.execute("SELECT COUNT(*) FROM loans WHERE status = 'pending'").fetchone()[0])
            return {
                "member": member,
                "loans": my_loans,
                "products": [dict(p) for p in LOAN_PRODUCTS],
                "co_makers": co_makers,
                "pending_approvals": pending_count,
            }
        finally:
            conn.close()

    @classmethod
    def apply_loan(cls, product_code: str, principal: float, term_months: int, co_maker_id: int, purpose: str) -> dict[str, Any]:
        cls.init_db()
        prod = LOAN_PRODUCT_MAP.get(str(product_code).strip().lower())
        if prod is None:
            raise RpcError("Invalid loan product selected", 422)
        try:
            amt = round(float(principal), 2)
            term = int(term_months)
            cm_id = int(co_maker_id)
        except (TypeError, ValueError) as exc:
            raise RpcError("Invalid loan amount, term, or co-maker", 422) from exc

        if amt < 2000 or amt > float(prod["max_amount"]):
            raise RpcError(f"Principal must be between PHP 2,000 and PHP {prod['max_amount']:,.0f}", 422)
        if term not in (6, 12, 18, 24):
            raise RpcError("Loan term must be 6, 12, 18, or 24 months", 422)
        clean_purpose = str(purpose or "").strip()[:140]
        if len(clean_purpose) < 4:
            raise RpcError("Please enter a loan purpose (at least 4 characters)", 422)

        with cls._lock:
            conn = cls._connect()
            try:
                member = cls._active_member_row(conn)
                mid = int(member["id"])
                if cm_id == mid:
                    raise RpcError("You cannot select yourself as your own co-maker", 422)
                cm = conn.execute("SELECT id FROM members WHERE id = ?", (cm_id,)).fetchone()
                if cm is None:
                    raise RpcError("Please select a valid cooperative co-maker", 422)

                seq = int(conn.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM loans").fetchone()[0])
                loan_no = f"LN-2026-{seq:03d}"
                monthly_pay = _calc_monthly_payment(amt, term, float(prod["monthly_rate"]))
                conn.execute(
                    """
                    INSERT INTO loans (loan_number, member_id, product_code, product_name, principal, term_months, monthly_rate, monthly_payment, remaining_balance, co_maker_id, purpose, status, reviewed_by, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', NULL, ?)
                    """,
                    (
                        loan_no,
                        mid,
                        prod["code"],
                        prod["name"],
                        amt,
                        term,
                        float(prod["monthly_rate"]),
                        monthly_pay,
                        amt,
                        cm_id,
                        clean_purpose,
                        _utc_now(),
                    ),
                )
                conn.commit()
            finally:
                conn.close()
        return cls.loans_snapshot()

    @classmethod
    def make_loan_payment(cls, loan_id: int) -> dict[str, Any]:
        cls.init_db()
        with cls._lock:
            conn = cls._connect()
            try:
                member = cls._active_member_row(conn)
                mid = int(member["id"])
                loan = conn.execute(
                    "SELECT * FROM loans WHERE id = ? AND member_id = ?", (int(loan_id), mid)
                ).fetchone()
                if loan is None:
                    raise RpcError("Loan not found for your account", 404)
                if loan["status"] != "active":
                    raise RpcError("Only active loans accept repayments", 422)
                pay = round(min(float(loan["remaining_balance"]), float(loan["monthly_payment"])), 2)
                if float(member["savings_balance"]) < pay:
                    raise RpcError("Insufficient Savings balance to cover this installment", 422)

                new_rem = round(max(0.0, float(loan["remaining_balance"]) - pay), 2)
                new_status = "paid" if new_rem <= 0.0 else "active"
                new_sav = round(float(member["savings_balance"]) - pay, 2)
                conn.execute(
                    "UPDATE loans SET remaining_balance = ?, status = ? WHERE id = ?",
                    (new_rem, new_status, int(loan_id)),
                )
                conn.execute("UPDATE members SET savings_balance = ? WHERE id = ?", (new_sav, mid))
                seq = int(conn.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM ledger").fetchone()[0])
                conn.execute(
                    """
                    INSERT INTO ledger (member_id, reference, account_type, tx_type, amount, balance_after, note, created_at)
                    VALUES (?, ?, 'Loan', 'payment', ?, ?, ?, ?)
                    """,
                    (mid, f"TX-{2600 + seq}", -pay, new_rem, f"Installment paid for {loan['loan_number']}", _utc_now()),
                )
                conn.commit()
            finally:
                conn.close()
        return cls.loans_snapshot()

    @classmethod
    def approvals_snapshot(cls) -> dict[str, Any]:
        cls.init_db()
        conn = cls._connect()
        try:
            actor = cls._active_member_row(conn)
            rows = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT l.*,
                           b.name AS borrower_name,
                           b.member_code AS borrower_code,
                           b.share_capital AS borrower_cbu,
                           cm.name AS co_maker_name
                    FROM loans l
                    JOIN members b ON b.id = l.member_id
                    JOIN members cm ON cm.id = l.co_maker_id
                    ORDER BY CASE l.status WHEN 'pending' THEN 0 ELSE 1 END, l.id DESC
                    """
                ).fetchall()
            ]
            pending = [r for r in rows if r["status"] == "pending"]
            history = [r for r in rows if r["status"] != "pending"][:10]
            return {
                "actor": actor,
                "pending": pending,
                "history": history,
                "pending_count": len(pending),
            }
        finally:
            conn.close()

    @classmethod
    def review_loan(cls, loan_id: int, decision: str) -> dict[str, Any]:
        cls.init_db()
        dec = str(decision).strip().lower()
        if dec not in ("approve", "decline"):
            raise RpcError("Decision must be 'approve' or 'decline'", 422)
        with cls._lock:
            conn = cls._connect()
            try:
                actor = cls._active_member_row(conn)
                if not actor.get("is_officer"):
                    raise RpcError("Officer role required (switch to Elena, Marco, or David)", 403)
                loan = conn.execute("SELECT * FROM loans WHERE id = ?", (int(loan_id),)).fetchone()
                if loan is None:
                    raise RpcError("Loan application not found", 404)
                if loan["status"] != "pending":
                    raise RpcError("Loan application has already been processed", 409)

                next_status = "active" if dec == "approve" else "declined"
                conn.execute(
                    "UPDATE loans SET status = ?, reviewed_by = ? WHERE id = ?",
                    (next_status, actor["name"], int(loan_id)),
                )
                if next_status == "active":
                    borrower = conn.execute(
                        "SELECT savings_balance FROM members WHERE id = ?", (int(loan["member_id"]),)
                    ).fetchone()
                    new_sav = round(float(borrower["savings_balance"]) + float(loan["principal"]), 2)
                    conn.execute(
                        "UPDATE members SET savings_balance = ? WHERE id = ?",
                        (new_sav, int(loan["member_id"])),
                    )
                    seq = int(conn.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM ledger").fetchone()[0])
                    conn.execute(
                        """
                        INSERT INTO ledger (member_id, reference, account_type, tx_type, amount, balance_after, note, created_at)
                        VALUES (?, ?, 'Savings', 'disbursement', ?, ?, ?, ?)
                        """,
                        (
                            int(loan["member_id"]),
                            f"TX-{2600 + seq}",
                            float(loan["principal"]),
                            new_sav,
                            f"Loan disbursement {loan['loan_number']} (approved by {actor['name']})",
                            _utc_now(),
                        ),
                    )
                conn.commit()
            finally:
                conn.close()
        return cls.approvals_snapshot()
