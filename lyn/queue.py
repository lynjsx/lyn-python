"""Durable zero-dependency Job Queue with retries, exponential backoff, unique keys,
dead-letter recovery, and realtime UI progress streaming (`job.progress(pct, msg)`).
"""

from __future__ import annotations

import json
import os
import secrets
import threading
import time
from typing import Any, Callable

from ._fs import FileLock, make_private_dir, write_private
from .env import Env
from .errors import RpcError
from .runtime.live_hub import LiveHub


class JobContext:
    def __init__(self, manager: QueueManager, record: dict[str, Any]) -> None:
        self._manager = manager
        self.id: str = record["id"]
        self.name: str = record["name"]
        self.payload: Any = record["payload"]
        self.attempts: int = record["attempts"]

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

    def define(self, name: str, handler: Callable[[Any, JobContext], Any], *, max_attempts: int = 3) -> None:
        self._handlers[str(name)] = {"handler": handler, "max_attempts": int(max_attempts)}

    def dispatch(
        self,
        name: str,
        payload: Any = None,
        *,
        delay: float = 0.0,
        max_attempts: int | None = None,
        unique_key: str | None = None,
    ) -> str:
        spec = self._handlers.get(str(name))
        now = time.time()
        with self._guard:
            if unique_key is not None:
                for existing in self._jobs.values():
                    if (
                        existing.get("unique_key") == unique_key
                        and existing.get("status") in ("queued", "running")
                    ):
                        return existing["id"]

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
                "error": None,
                "result": None,
            }
            self._jobs[jid] = rec
            self._order.append(jid)
            self._persist(rec)
        self._publish_progress(rec)
        return jid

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
            rec = self._jobs.get(str(job_id))
            if rec is None:
                return None
            rec["percent"] = int(percent)
            if message is not None:
                rec["message"] = message
            if status is not None:
                rec["status"] = status
            if extra is not None:
                rec["extra"] = extra
            self._persist(rec)
        self._publish_progress(rec)
        return dict(rec)

    def progress(self, job_id: str) -> dict[str, Any] | None:
        with self._guard:
            rec = self._jobs.get(str(job_id))
            if rec is None:
                return None
            error, message = rec["error"], rec["message"]
            if error is not None and Env.is_production():
                # This goes to the visitor who waits for the job; the exception's own text (a DSN, a path, SQL)
                # stays in failed_jobs() and stats().
                public = rec.get("public_error") or "Internal Server Error"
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
        ts = time.time() if now is None else float(now)
        rec: dict[str, Any] | None = None
        with self._guard:
            for jid in self._order:
                j = self._jobs.get(jid)
                if j and j["status"] == "queued" and j["available_at"] <= ts:
                    rec = j
                    rec["status"] = "running"
                    rec["attempts"] += 1
                    self._persist(rec)
                    break
        if rec is None:
            return None

        self._publish_progress(rec)
        spec = self._handlers.get(rec["name"])
        if spec is None:
            return self._fail_job(rec, f"No job handler defined for '{rec['name']}'")

        try:
            ctx = JobContext(self, rec)
            res = spec["handler"](rec["payload"], ctx)
            with self._guard:
                rec["status"] = "completed"
                rec["percent"] = 100
                if rec["message"] == "Queued":
                    rec["message"] = "Completed"
                rec["result"] = res
                rec["error"] = None
                self._persist(rec)
            self._publish_progress(rec)
            return dict(rec)
        except Exception as exc:
            return self._fail_job(rec, str(exc), str(exc) if isinstance(exc, RpcError) else None)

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
            for rec in self._jobs.values():
                if rec["status"] == "failed" and (job_id is None or rec["id"] == job_id):
                    rec["status"] = "queued"
                    rec["attempts"] = 0
                    rec["available_at"] = time.time()
                    rec["error"] = None
                    rec["message"] = "Re-queued"
                    self._persist(rec)
                    count += 1
        return count

    def stats(self) -> dict[str, Any]:
        with self._guard:
            all_jobs = list(self._jobs.values())
            return {
                "queued": sum(1 for j in all_jobs if j["status"] == "queued"),
                "running": sum(1 for j in all_jobs if j["status"] == "running"),
                "completed": sum(1 for j in all_jobs if j["status"] == "completed"),
                "failed": sum(1 for j in all_jobs if j["status"] == "failed"),
                "recent": list(reversed(all_jobs[-25:])),
            }

    def failed_jobs(self) -> list[dict[str, Any]]:
        with self._guard:
            return [dict(j) for j in self._jobs.values() if j["status"] == "failed"]

    def _fail_job(self, rec: dict[str, Any], err_msg: str, public_error: str | None = None) -> dict[str, Any]:
        with self._guard:
            rec["error"] = err_msg
            rec["public_error"] = public_error
            if rec["attempts"] < rec["max_attempts"]:
                rec["status"] = "queued"
                rec["available_at"] = time.time() + (2 ** rec["attempts"])
                rec["message"] = f"Retry {rec['attempts']}/{rec['max_attempts']}: {err_msg}"
            else:
                rec["status"] = "failed"
                rec["message"] = f"Failed: {err_msg}"
            self._persist(rec)
        self._publish_progress(rec)
        return dict(rec)

    def _publish_progress(self, rec: dict[str, Any]) -> None:
        LiveHub.notify(f"job:{rec['id']}", self.progress(rec["id"]))
        LiveHub.notify(
            "jobs",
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
        cls._manager = QueueManager(storage_dir=directory)
        return cls._manager

    @classmethod
    def define(cls, name: str, handler: Callable[[Any, JobContext], Any] | None = None, *, max_attempts: int = 3) -> Any:
        if handler is not None:
            cls.manager().define(name, handler, max_attempts=max_attempts)
            return handler

        def decorator(fn: Callable[[Any, JobContext], Any]) -> Callable[[Any, JobContext], Any]:
            cls.manager().define(name, fn, max_attempts=max_attempts)
            return fn

        return decorator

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
    def reset(cls) -> None:
        cls._manager = QueueManager()
