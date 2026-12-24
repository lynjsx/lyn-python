"""Durable zero-dependency Job Queue with retries, exponential backoff, unique keys, priorities, owners, leases (a job
whose worker died is taken by another one), dead-letter recovery, and realtime UI progress (`job.progress(pct, msg)`).

Jobs are in this process's memory, in a folder (`Queue.use_directory`) or in a table (`Queue.use_database`): with the
last two, `lynpy queue:work` runs what the web process dispatches.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import threading
import time
from contextlib import nullcontext
from typing import Any, Callable

from ._fs import FileLock, make_private_dir, write_private
from .errors import RpcError
from .runtime.live_hub import LiveHub

log = logging.getLogger("lyn")

# Seconds a worker holds a job before another may take it: its worker died, or hangs
DEFAULT_LEASE = 300.0

# Jobs the framework itself defines (Mail.queue): known to every manager
BUILTIN_JOBS: dict[str, dict[str, Any]] = {}


def builtin_job(name: str, handler: Callable[[Any, JobContext], Any], *, max_attempts: int = 3) -> None:
    BUILTIN_JOBS[name] = {"handler": handler, "max_attempts": max_attempts, "lease_seconds": DEFAULT_LEASE}


def _json_safe(value: Any) -> Any:
    """What a job returns, as the JSON it is stored and sent as; None for what has none (an object that holds itself)."""
    try:
        return json.loads(json.dumps(value, default=str))
    except (TypeError, ValueError, RecursionError):
        return None


class JobContext:
    def __init__(self, manager: QueueManager, record: dict[str, Any]) -> None:
        self._manager = manager
        self.id: str = record["id"]
        self.name: str = record["name"]
        self.payload: Any = record["payload"]
        self.attempts: int = record["attempts"]
        self.owner: str | None = record.get("owner")

    def extend_lease(self) -> bool:
        """For a job that runs longer than its lease without reporting progress (which extends it too): call this, or
        another worker takes the job."""
        return self._manager.extend_lease(self.id)

    def progress(self, percent: int, message: str | None = None, extra: Any = None) -> dict[str, Any] | None:
        pct = min(max(int(percent), 0), 100)
        return self._manager.update_progress(
            self.id,
            percent=pct,
            message=message,
            status="completed" if pct >= 100 else "running",
            extra=extra,
        )


class _Guard:
    """`with guard:` holds the manager's lock and, with a storage directory, the one between processes; then it takes
    over what other processes wrote there."""

    def __init__(self, manager: QueueManager) -> None:
        self._manager = manager

    def __enter__(self) -> None:
        m = self._manager
        m._lock.acquire()
        try:
            if m._dir_lock is not None:
                m._dir_lock.__enter__()
                try:
                    m._sync()
                except BaseException:
                    m._dir_lock.__exit__()
                    raise
        except BaseException:
            m._lock.release()
            raise

    def __exit__(self, *exc: Any) -> None:
        try:
            if self._manager._dir_lock is not None:
                self._manager._dir_lock.__exit__()
        finally:
            self._manager._lock.release()


class QueueManager:
    def __init__(self, storage_dir: str | None = None) -> None:
        self._storage_dir = os.path.abspath(storage_dir) if storage_dir else None
        if self._storage_dir:
            make_private_dir(self._storage_dir)
        self._handlers: dict[str, dict[str, Any]] = {}
        self._jobs: dict[str, dict[str, Any]] = {}
        self._order: list[str] = []
        self._lock = threading.Lock()
        self._dir_lock = FileLock(os.path.join(self._storage_dir, ".lock")) if self._storage_dir else None
        self._seen_mark: bytes | None = None
        self._stamps: dict[str, tuple[int, ...]] = {}
        self._guard = _Guard(self)
        with self._guard:
            pass

    def define(
        self,
        name: str,
        handler: Callable[[Any, JobContext], Any],
        *,
        max_attempts: int = 3,
        lease_seconds: float = DEFAULT_LEASE,
    ) -> None:
        self._handlers[str(name)] = {
            "handler": handler,
            "max_attempts": int(max_attempts),
            "lease_seconds": float(lease_seconds),
        }

    def _spec(self, name: str) -> dict[str, Any] | None:
        return self._handlers.get(name) or BUILTIN_JOBS.get(name)

    def _lease(self, rec: dict[str, Any], now: float | None = None) -> float:
        spec = self._spec(rec["name"])
        return (time.time() if now is None else now) + float(spec["lease_seconds"] if spec else DEFAULT_LEASE)

    def dispatch(
        self,
        name: str,
        payload: Any = None,
        *,
        delay: float = 0.0,
        max_attempts: int | None = None,
        unique_key: str | None = None,
        priority: int = 0,
        owner: Any = None,
    ) -> str:
        """`unique_key`: while a job with it waits or runs, its id is returned instead of a second job. `priority`: a
        higher one runs first. `owner`: the id of the user it is for (see job_guard)."""
        spec = self._spec(str(name))
        now = time.time()
        with self._guard:
            if unique_key is not None:
                existing = self._with_key(unique_key)
                if existing is not None:
                    return str(existing["id"])

            jid = f"job_{secrets.token_hex(16)}"
            rec: dict[str, Any] = {
                "id": jid,
                "name": str(name),
                "payload": {} if payload is None else payload,
                "status": "queued",
                "percent": 0,
                "message": "Queued",
                "attempts": 0,
                "max_attempts": max_attempts if max_attempts is not None else (spec["max_attempts"] if spec else 3),
                "available_at": now + float(delay),
                "created_at": now,
                "unique_key": unique_key,
                "priority": int(priority),
                "owner": None if owner is None else str(owner),
                "lease_until": None,
                "error": None,
                "result": None,
            }
            taken = self._add(rec)
        if taken is not None:
            return taken
        self._publish_progress(rec)
        return jid

    # --- the store: memory, and a folder that mirrors it (DatabaseQueueManager has a table instead) ---

    def _load(self, job_id: str) -> dict[str, Any] | None:
        return self._jobs.get(str(job_id))

    def _records(self) -> list[dict[str, Any]]:
        return [self._jobs[j] for j in self._order if j in self._jobs]

    def _with_key(self, unique_key: str) -> dict[str, Any] | None:
        for rec in self._jobs.values():
            if rec.get("unique_key") == unique_key and rec.get("status") in ("queued", "running"):
                return rec
        return None

    def _add(self, rec: dict[str, Any]) -> str | None:
        """Stores a new job. The id of another one when that has its unique key."""
        self._jobs[rec["id"]] = rec
        self._order.append(rec["id"])
        self._persist(rec)
        return None

    def _claim(self, now: float) -> dict[str, Any] | None:
        """The next job to run, taken: queued and due, or running with a lease that ended (its worker died). The
        highest priority first, then the oldest."""
        best: dict[str, Any] | None = None
        for rec in self._records():
            if self._claimable(rec, now) and (best is None or rec.get("priority", 0) > best.get("priority", 0)):
                best = rec
        if best is not None:
            self._take(best, now)
            self._persist(best)
        return best

    @staticmethod
    def _claimable(rec: dict[str, Any], now: float) -> bool:
        if rec["status"] == "queued":
            return bool(rec["available_at"] <= now)
        return rec["status"] == "running" and (rec.get("lease_until") or float("inf")) <= now

    def _take(self, rec: dict[str, Any], now: float) -> None:
        rec["status"] = "running"
        rec["attempts"] += 1
        rec["lease_until"] = self._lease(rec, now)

    def _mine(self, rec: dict[str, Any]) -> bool:
        """Whether this worker still has the job: after its lease ended, another one may have taken it."""
        stored = self._load(rec["id"])
        return stored is not None and stored["attempts"] == rec["attempts"]

    def update_progress(
        self,
        job_id: str,
        *,
        percent: int,
        message: str | None = None,
        status: str | None = None,
        extra: Any = None,
    ) -> dict[str, Any] | None:
        with self._guard:
            rec = self._load(job_id)
            if rec is None:
                return None
            rec["percent"] = int(percent)
            if rec["status"] == "running":
                rec["lease_until"] = self._lease(rec)
            if message is not None:
                rec["message"] = message
            if status is not None:
                rec["status"] = status
            if extra is not None:
                rec["extra"] = extra
            self._persist(rec)
        self._publish_progress(rec)
        return dict(rec)

    def extend_lease(self, job_id: str) -> bool:
        with self._guard:
            rec = self._load(job_id)
            if rec is None or rec["status"] != "running":
                return False
            rec["lease_until"] = self._lease(rec)
            self._persist(rec)
            return True

    def owner_of(self, job_id: str) -> str | None:
        with self._guard:
            rec = self._load(job_id)
            return rec.get("owner") if rec else None

    def job_guard(self, user_key: str = "id") -> Callable[[Any, str], bool]:
        """A guard for the progress channels that lets in only the user a job was dispatched for (`owner=`):
        `Live.channel("job:*", Queue.job_guard())`. `user_key`: the field of the signed-in user that holds the id."""

        def guard(user: Any, channel: str) -> bool:
            uid = user.get(user_key) if isinstance(user, dict) else getattr(user, user_key, None)
            owner = self.owner_of(str(channel).removeprefix("job:"))
            return owner is not None and uid is not None and str(uid) == owner

        return guard

    def progress(self, job_id: str) -> dict[str, Any] | None:
        with self._guard:
            rec = self._load(job_id)
            if rec is None:
                return None
            error, message = rec["error"], rec["message"]
            if error is not None:
                # This goes to the visitor who waits for the job, who may sit behind a tunnel in development too; the
                # exception's own text (a DSN, a path, SQL) stays in Studio, the log, failed_jobs() and stats().
                public = rec.get("public_error") or "The job failed"
                message = str(message).replace(error, public) if error else message
                error = public
            return {
                "id": rec["id"],
                "name": rec["name"],
                "status": rec["status"],
                "percent": rec["percent"],
                "message": message,
                "attempts": rec["attempts"],
                "error": error,
                "result": rec["result"],
            }

    def work_next(self, *, now: float | None = None) -> dict[str, Any] | None:
        from .db import Db

        ts = time.time() if now is None else float(now)
        with self._guard:
            claimed = self._claim(ts)
            # A copy: what another worker does with the job once the lease has ended must not show up here
            rec = dict(claimed) if claimed else None
        if rec is None:
            return None
        if rec["attempts"] > rec["max_attempts"]:
            return self._fail_job(rec, "The worker that ran the job stopped before it was done")

        self._publish_progress(rec)
        spec = self._spec(rec["name"])
        if spec is None:
            return self._fail_job(rec, f"No job handler defined for '{rec['name']}'")

        try:
            with Db.nothing_left_open(f"the job {rec['name']}"):
                res = _json_safe(spec["handler"](rec["payload"], JobContext(self, rec)))
        except Exception as exc:
            log.warning("job %s (%s) failed: %s", rec["name"], rec["id"], type(exc).__name__, exc_info=exc)
            return self._fail_job(rec, str(exc), str(exc) if isinstance(exc, RpcError) else None, type(exc).__name__)
        with self._guard:
            # Progress went to the store: from what it has now
            stored = self._load(rec["id"])
            if stored is None or not self._mine(rec):
                return rec
            stored.update(status="completed", percent=100, result=res, error=None, lease_until=None, available_at=time.time())
            if stored["message"] == "Queued":
                stored["message"] = "Completed"
            self._persist(stored)
            done = dict(stored)
        self._publish_progress(done)
        return done

    def work(
        self,
        *,
        stop: Callable[[], bool] = lambda: False,
        sleep: float = 0.5,
        on_job: Callable[[dict[str, Any]], Any] | None = None,
    ) -> int:
        """Runs jobs until `stop()` is true (asked between two jobs), waiting `sleep` seconds when none is due.
        Returns how many it ran."""
        count = 0
        while not stop():
            job = self.work_next()
            if job is None:
                time.sleep(sleep)
                continue
            count += 1
            if on_job is not None:
                on_job(job)
        return count

    def work_all(self, *, now: float | None = None) -> list[dict[str, Any]]:
        ran: list[dict[str, Any]] = []
        while True:
            job = self.work_next(now=now)
            if job is None:
                break
            ran.append(job)
        return ran

    def retry_failed(self, job_id: str | None = None) -> int:
        count = 0
        with self._guard:
            for rec in self._records():
                if rec["status"] == "failed" and (job_id is None or rec["id"] == job_id):
                    if rec.get("unique_key") is not None and self._with_key(rec["unique_key"]) is not None:
                        continue  # the same work waits or runs already
                    rec["status"] = "queued"
                    rec["attempts"] = 0
                    rec["percent"] = 0
                    rec["available_at"] = time.time()
                    rec["error"] = None
                    rec["message"] = "Re-queued"
                    count += self._requeue(rec)
        return count

    def _requeue(self, rec: dict[str, Any]) -> bool:
        """Stores a failed job that is to run again. False when somebody else has done so meanwhile."""
        self._persist(rec)
        return True

    def forget_failed(self, job_id: str | None = None) -> int:
        """Removes a failed job (or every failed one, without an id) from the store; returns how many."""
        removed = 0
        with self._guard:
            for rec in self._records():
                if rec["status"] == "failed" and (job_id is None or rec["id"] == job_id):
                    removed += self._remove(rec["id"])
        return removed

    def store_is_there(self) -> tuple[bool, bool]:
        """For Studio: whether the jobs' store is connected, and whether it is made. (Asking makes nothing.)"""
        return True, True

    def counts(self) -> dict[str, int]:
        """For Studio: how many jobs wait (`pending`), wait for a later time (`delayed`), run (`reserved`), have failed."""
        now = time.time()
        with self._guard:
            records = self._records()
            waits = [r for r in records if r["status"] == "queued"]
            pending = sum(1 for r in waits if (r.get("available_at") or 0) <= now)
            by_status = [r["status"] for r in records]
        return {"pending": pending, "delayed": len(waits) - pending, "reserved": by_status.count("running"), "failed": by_status.count("failed")}

    def newest(self, active: int, failed: int, recent: int) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        """For Studio's lists: the first jobs that wait or run, those that failed last, and those dispatched last (copies)."""
        with self._guard:
            records = [dict(r) for r in self._records()]
        dead = sorted((r for r in records if r["status"] == "failed"), key=self.updated_at, reverse=True)
        return [r for r in records if r["status"] in ("queued", "running")][:active], dead[:failed], records[::-1][:recent]

    def is_failed(self, job_id: str) -> bool:
        with self._guard:
            rec = self._load(job_id)
            return rec is not None and rec["status"] == "failed"

    def records(self) -> list[dict[str, Any]]:
        """Every job the store has, oldest first (copies): what Lyn Studio's Queue view shows."""
        with self._guard:
            return [dict(r) for r in self._records()]

    def updated_at(self, rec: dict[str, Any]) -> float:
        """When a job of records() last changed. Its record has no column for that, but says so: a progress report
        renews the lease of a running job, and `available_at` of a finished one is when it finished."""
        if rec["status"] == "running" and rec.get("lease_until"):
            return float(rec["lease_until"]) - (self._lease(rec, 0.0))
        if rec["status"] in ("completed", "failed"):
            return float(rec["available_at"])
        if rec.get("attempts"):
            return float(rec["available_at"]) - 2 ** int(rec["attempts"])  # waits after a failed attempt
        return float(rec["created_at"])

    def _remove(self, job_id: str) -> bool:
        self._jobs.pop(job_id, None)
        self._order = [j for j in self._order if j != job_id]
        self._stamps.pop(job_id, None)
        if self._storage_dir:
            try:
                os.remove(os.path.join(self._storage_dir, f"{job_id}.json"))
            except OSError:
                pass
            if self._dir_lock is not None:
                self._seen_mark = self._dir_lock.changed()
        return True

    def stats(self) -> dict[str, Any]:
        with self._guard:
            all_jobs = self._records()
            return {
                "queued": sum(1 for j in all_jobs if j["status"] == "queued"),
                "running": sum(1 for j in all_jobs if j["status"] == "running"),
                "completed": sum(1 for j in all_jobs if j["status"] == "completed"),
                "failed": sum(1 for j in all_jobs if j["status"] == "failed"),
                "recent": list(reversed(all_jobs[-25:])),
            }

    def failed_jobs(self) -> list[dict[str, Any]]:
        with self._guard:
            return [dict(j) for j in self._records() if j["status"] == "failed"]

    def _fail_job(
        self, rec: dict[str, Any], err_msg: str, public_error: str | None = None, error_class: str | None = None
    ) -> dict[str, Any]:
        with self._guard:
            stored = self._load(rec["id"])
            if stored is None or not self._mine(rec):
                return rec
            rec = stored
            rec["attempts"] = min(rec["attempts"], rec["max_attempts"])
            rec["lease_until"] = None
            rec["error"] = err_msg
            rec["public_error"] = public_error
            rec["error_class"] = error_class
            if rec["attempts"] < rec["max_attempts"]:
                rec["status"] = "queued"
                rec["available_at"] = time.time() + (2 ** rec["attempts"])
                rec["message"] = f"Retry {rec['attempts']}/{rec['max_attempts']}: {err_msg}"
            else:
                rec["status"] = "failed"
                rec["available_at"] = time.time()
                rec["message"] = f"Failed: {err_msg}"
            self._persist(rec)
            rec = dict(rec)
        self._publish_progress(rec)
        return rec

    def _publish_progress(self, rec: dict[str, Any], conn: Any = None) -> None:
        LiveHub.notify_written(f"job:{rec['id']}", conn, self.progress(rec["id"]))
        LiveHub.notify_written(
            "jobs",
            conn,
            {"id": rec["id"], "name": rec["name"], "status": rec["status"], "percent": rec["percent"]},
        )

    def _persist(self, rec: dict[str, Any]) -> None:
        if not self._storage_dir:
            return
        path = os.path.join(self._storage_dir, f"{rec['id']}.json")
        write_private(path, json.dumps(rec, default=str))
        self._stamps[rec["id"]] = self._stamp(os.stat(path))
        if self._dir_lock is not None:
            self._seen_mark = self._dir_lock.changed()

    @staticmethod
    def _stamp(st: os.stat_result) -> tuple[int, ...]:
        return (st.st_ino, st.st_mtime_ns, st.st_size)

    def _sync(self) -> None:
        """Reads the job files other processes added, changed or removed since the last time (the locks are held)."""
        assert self._storage_dir is not None and self._dir_lock is not None
        mark = self._dir_lock.mark()
        if mark == self._seen_mark:
            return
        if not mark:
            mark = self._dir_lock.changed()
        fresh: list[dict[str, Any]] = []
        present: set[str] = set()
        for entry in os.scandir(self._storage_dir):
            if not (entry.name.startswith("job_") and entry.name.endswith(".json")):
                continue
            jid = entry.name[:-5]
            present.add(jid)
            try:
                stamp = self._stamp(os.stat(entry.path))
                if self._stamps.get(jid) == stamp:
                    continue
                with open(entry.path, "r", encoding="utf-8") as fh:
                    rec = json.load(fh)
                if rec["id"] != jid or not self._REQUIRED <= rec.keys():
                    continue
                float(rec["created_at"])
            except Exception:
                continue
            self._stamps[jid] = stamp
            known = self._jobs.get(jid)
            if known is not None:
                known.clear()  # in place: the record may be in use by a running job
                known.update(rec)
            else:
                self._jobs[jid] = rec
                fresh.append(rec)
        self._order.extend(r["id"] for r in sorted(fresh, key=lambda r: float(r["created_at"])))
        gone = self._jobs.keys() - present
        if gone:
            for jid in gone:
                del self._jobs[jid]
                self._stamps.pop(jid, None)
            self._order = [j for j in self._order if j not in gone]
        self._seen_mark = mark

    _REQUIRED = frozenset(
        ("name", "payload", "status", "percent", "message", "attempts", "max_attempts", "available_at", "created_at")
        + ("error", "result")
    )


class DatabaseQueueManager(QueueManager):
    """Jobs in the table `_lyn_jobs` of a Db connection. A worker takes a job with one UPDATE that names the state it
    saw, so of several workers only one gets it. A job dispatched in a transaction is there once it commits."""

    TABLE = "_lyn_jobs"
    _TEXT = ("payload", "result", "extra")

    def __init__(self, connection: str = "default") -> None:
        self._connection = str(connection)
        self._ready: Any = None
        self._has_error_class = True
        super().__init__()
        # The database keeps the steps apart. (A lock held while waiting for the connection, which a thread in a
        # transaction has when it dispatches a job, would stop both.)
        self._guard = nullcontext()  # type: ignore[assignment]

    def store_is_there(self) -> tuple[bool, bool]:
        from .db import Db

        if not Db.has_connection(self._connection):
            return False, False
        return True, Db.connection(self._connection).has_table(self.TABLE)

    def _table(self) -> Any:
        from .db import Db

        conn = Db.connection(self._connection)
        if self._ready is not conn:
            Db.Schema(conn).create_missing(self.TABLE, self._columns)
            # (a table made by an older version has no such column)
            self._has_error_class = self._told_of_errors(conn) or self._add_error_class(conn)
            if not conn.in_transaction():  # (a rollback would take the new table away again)
                self._ready = conn
        return conn.table(self.TABLE)

    def _told_of_errors(self, conn: Any) -> bool:
        return any(c["name"] == "error_class" for c in conn.columns(self.TABLE))

    def _add_error_class(self, conn: Any) -> bool:
        if conn.in_transaction():
            return False  # (next time: MySQL would commit it)
        try:
            conn.execute(f"ALTER TABLE {conn.quote_ident(self.TABLE)} ADD COLUMN error_class VARCHAR(190)")
        except Exception as exc:
            if self._told_of_errors(conn):
                return True  # another process was faster
            log.warning("the table %s has no column error_class, and it can't be added: %s", self.TABLE, type(exc).__name__)
            return False
        return True

    @staticmethod
    def _columns(t: Any) -> None:
        t.string("id", 40).unique()
        t.string("name", 190)
        t.string("status", 20)
        t.integer("percent")
        t.integer("attempts")
        t.integer("max_attempts")
        t.integer("priority")
        for name in ("available_at", "created_at"):
            t.float(name)
        t.float("lease_until").nullable()
        t.text("unique_key").nullable()
        # The key's hash while the job waits or runs, else NULL: the database itself refuses a second one
        t.string("active_key", 64).nullable().unique()
        t.string("owner", 190).nullable()
        t.string("error_class", 190).nullable()
        for name in ("payload", "message", "error", "public_error", "result", "extra"):
            t.long_text(name).nullable()
        t.index("status", "available_at")

    def _row(self, rec: dict[str, Any]) -> dict[str, Any]:
        row = {k: rec.get(k) for k in ("id", "name", "status", "percent", "attempts", "max_attempts", "priority", "available_at",
                                       "created_at", "lease_until", "unique_key", "owner", "message", "error", "public_error")}
        row.update({k: json.dumps(rec.get(k), default=str) for k in self._TEXT})
        if self._has_error_class:
            row["error_class"] = rec.get("error_class")
        key = rec.get("unique_key")
        active = key is not None and rec["status"] in ("queued", "running")
        row["active_key"] = hashlib.sha256(str(key).encode("utf-8")).hexdigest() if active else None
        return row

    def _record(self, row: dict[str, Any] | None) -> dict[str, Any] | None:
        if row is None:
            return None
        rec = {k: v for k, v in row.items() if k != "active_key"}
        for k in self._TEXT:
            rec[k] = json.loads(rec[k]) if rec[k] else None
        return rec

    def _load(self, job_id: str) -> dict[str, Any] | None:
        return self._record(self._table().where("id", str(job_id)).first())

    def _records(self) -> list[dict[str, Any]]:
        return [r for r in map(self._record, self._table().order_by("created_at").get()) if r]

    def _with_key(self, unique_key: str) -> dict[str, Any] | None:
        digest = hashlib.sha256(str(unique_key).encode("utf-8")).hexdigest()
        return self._record(self._table().where("active_key", digest).first())

    def _add(self, rec: dict[str, Any]) -> str | None:
        table = self._table()
        try:
            with table._conn.transaction():  # (in the caller's transaction: a savepoint, which the refusal ends)
                table.insert(self._row(rec))
            return None
        except Exception:
            other = self._with_key(rec["unique_key"]) if rec["unique_key"] is not None else None
            if other is None:
                raise
            return str(other["id"])

    def _remove(self, job_id: str) -> bool:
        # (only while it is still failed: somebody may have retried it since it was read)
        return bool(self._table().where({"id": str(job_id), "status": "failed"}).delete())

    def _requeue(self, rec: dict[str, Any]) -> bool:
        # The update names the state it saw, so a second retry can't queue a job again that already runs
        row = self._row(rec)
        try:
            with self._table()._conn.transaction():
                return bool(self._table().where({"id": row.pop("id"), "status": "failed"}).update(row))
        except Exception:
            if rec["unique_key"] is not None and self._with_key(rec["unique_key"]) is not None:
                return False  # the same work was dispatched meanwhile
            raise

    def _persist(self, rec: dict[str, Any]) -> None:
        row = self._row(rec)
        self._table().where("id", row.pop("id")).update(row)

    def _claim(self, now: float) -> dict[str, Any] | None:
        while True:
            row = (
                self._table()
                .where(lambda q: q.where("status", "queued").where("available_at", "<=", now))
                .or_where(lambda q: q.where("status", "running").where("lease_until", "<=", now))
                .order_by("priority", "desc")
                .order_by("created_at")
                .first()
            )
            rec = self._record(row)
            if rec is None:
                return None
            seen = {"id": rec["id"], "status": rec["status"], "attempts": rec["attempts"]}
            self._take(rec, now)
            took = {k: rec[k] for k in ("status", "attempts", "lease_until")}
            if self._table().where(seen).update(took):
                return rec
            # Another worker was faster: the next one

    def stats(self) -> dict[str, Any]:
        counts = dict.fromkeys(("queued", "running", "completed", "failed"), 0)
        for row in self._table().select("status", "COUNT(*) AS n").group_by("status").get():
            counts[row["status"]] = int(row["n"])
        recent = self._table().order_by("created_at", "desc").limit(25).get()
        return {**counts, "recent": [self._record(r) for r in recent]}

    def counts(self) -> dict[str, int]:
        table, now = self._table, time.time()
        by_status = {r["status"]: int(r["n"]) for r in table().select("status", "COUNT(*) AS n").group_by("status").get()}
        delayed = int(table().where("status", "queued").where("available_at", ">", now).count())
        pending = max(0, by_status.get("queued", 0) - delayed)
        return {"pending": pending, "delayed": delayed, "reserved": by_status.get("running", 0), "failed": by_status.get("failed", 0)}

    def newest(self, active: int, failed: int, recent: int) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        """(Only these rows are read: a table keeps every job that was ever done.)"""
        table = self._table
        rows = (
            table().where_in("status", ["queued", "running"]).order_by("created_at").limit(active),
            table().where("status", "failed").order_by("available_at", "desc").limit(failed),  # (when it failed: see updated_at)
            table().order_by("created_at", "desc").limit(recent),
        )
        first, dead, last = ([r for r in map(self._record, q.get()) if r] for q in rows)
        return first, dead, last

    def failed_jobs(self) -> list[dict[str, Any]]:
        rows = self._table().where("status", "failed").order_by("created_at").get()
        return [r for r in map(self._record, rows) if r]

    def _publish_progress(self, rec: dict[str, Any]) -> None:
        from .db import LiveNotice

        # Once it can be read: a page that asks for the job before the commit would find nothing
        on = self._table()._conn
        on.after_commit(LiveNotice(f"job:{rec['id']}", lambda: super(DatabaseQueueManager, self)._publish_progress(rec, on)))


class Queue:
    JobContext = JobContext
    Manager = QueueManager

    _manager: QueueManager | None = None

    @classmethod
    def manager(cls) -> QueueManager:
        if cls._manager is None:
            cls._manager = QueueManager()
        return cls._manager

    @classmethod
    def use_directory(cls, directory: str) -> QueueManager:
        return cls._use(QueueManager(storage_dir=directory))

    @classmethod
    def use_database(cls, connection: str = "default") -> QueueManager:
        """Jobs in a table of a Db connection, for the web process and its workers on any machine."""
        return cls._use(DatabaseQueueManager(connection))

    @classmethod
    def _use(cls, manager: QueueManager) -> QueueManager:
        if cls._manager is not None:
            manager._handlers.update(cls._manager._handlers)  # defined before the store was chosen
        cls._manager = manager
        return manager

    @classmethod
    def is_shared(cls) -> bool:
        """Whether another process sees the jobs dispatched here."""
        manager = cls.manager()
        return manager._storage_dir is not None or isinstance(manager, DatabaseQueueManager)

    @classmethod
    def define(
        cls,
        name: str,
        handler: Callable[[Any, JobContext], Any] | None = None,
        *,
        max_attempts: int = 3,
        lease_seconds: float = DEFAULT_LEASE,
    ) -> Any:
        """`@Queue.define("export", lease_seconds=60)`. A worker that says nothing for `lease_seconds` is taken for
        dead and another one runs the job: report progress, or call `job.extend_lease()`, in a long one."""
        if handler is not None:
            cls.manager().define(name, handler, max_attempts=max_attempts, lease_seconds=lease_seconds)
            return handler

        def decorator(fn: Callable[[Any, JobContext], Any]) -> Callable[[Any, JobContext], Any]:
            cls.manager().define(name, fn, max_attempts=max_attempts, lease_seconds=lease_seconds)
            return fn

        return decorator

    @classmethod
    def job_guard(cls, user_key: str = "id") -> Callable[[Any, str], bool]:
        """Lets a `job:<id>` channel's progress out only to the user it was dispatched for (`owner=user["id"]`):
        `Live.channel("job:*", Queue.job_guard())`."""
        return lambda user, channel: cls.manager().job_guard(user_key)(user, channel)

    @classmethod
    def work(cls, **opts: Any) -> int:
        return cls.manager().work(**opts)

    @classmethod
    def dispatch(cls, name: str, payload: Any = None, **opts: Any) -> str:
        return cls.manager().dispatch(name, payload, **opts)

    @classmethod
    def progress(cls, job_id: str) -> dict[str, Any] | None:
        return cls.manager().progress(job_id)

    @classmethod
    def work_next(cls, **opts: Any) -> dict[str, Any] | None:
        return cls.manager().work_next(**opts)

    @classmethod
    def work_all(cls, **opts: Any) -> list[dict[str, Any]]:
        return cls.manager().work_all(**opts)

    @classmethod
    def retry_failed(cls, job_id: str | None = None) -> int:
        return cls.manager().retry_failed(job_id)

    @classmethod
    def stats(cls) -> dict[str, Any]:
        return cls.manager().stats()

    @classmethod
    def failed_jobs(cls) -> list[dict[str, Any]]:
        return cls.manager().failed_jobs()

    @classmethod
    def forget_failed(cls, job_id: str | None = None) -> int:
        return cls.manager().forget_failed(job_id)

    @classmethod
    def reset(cls) -> None:
        cls._manager = QueueManager()
