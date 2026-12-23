"""Lyn Studio's Schedules page: the scheduled tasks with what is known of their runs, and Run now.

Run now starts `lynpy schedule:run` for one task, a process of its own: the task runs as it does from the scheduler
(nobody is signed in, there is no request), one that ends its process or crashes doesn't take the server along, and a long
one goes on when Studio has stopped waiting.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime
from typing import Any

from . import _masking
from ._fs import FILE_MODE, private_temp, try_lock, unlock
from .activity_store import ActivityStore
from .schedule import Schedule, ScheduledTask

# Seconds Studio waits for the end. A WSGI or ASGI server may have one worker, which answers nobody else in that time.
WAIT = 30.0
WAIT_IN_WORKER = 3.0
STILL_RUNNING = "Not run: it is still running"
PACKAGE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

log = logging.getLogger("lyn")


def task_id(index: int, task: ScheduledTask) -> str:
    """What schedules/run takes: the task's position and name, so that the id of a task that was moved or renamed since
    finds nothing rather than another one."""
    return f"{index}:{_masking.valid(task.name)}"


def find(wanted: str) -> ScheduledTask | None:
    return next((t for i, t in enumerate(Schedule.tasks()) if task_id(i, t) == wanted), None)


def listing(store: ActivityStore) -> list[dict[str, Any]]:
    tasks = Schedule.tasks()
    runs = store.runs()
    out = []
    for index, (task, key) in enumerate(zip(tasks, store.task_keys(tasks))):
        problem = following = None
        try:
            following = next(iter(Schedule.next_runs(task)), None)
        except Exception as exc:
            problem = _masking.message(exc) or type(exc).__name__
        known = runs.get(key, {"running": False, "last": None})
        out.append(
            {
                "id": task_id(index, task),
                "name": _masking.valid(task.name),
                "description": None,  # tasks have none here
                "expression": task.expression,
                "timezone": None if task.timezone is None else str(task.timezone),
                "problem": problem,
                "nextRun": None if following is None else int(following.timestamp()),
                "running": known["running"],
                "lastRun": known["last"],
            }
        )
    return out


def _failed(error: str) -> dict[str, Any]:
    return {"ok": False, "status": "failed", "durationMs": None, "error": error}


def python() -> str:
    """The python command: this process's own program, unless it is a server that has Python inside (uWSGI, mod_wsgi)."""
    own = sys.executable or ""
    if os.path.basename(own).lower().startswith(("python", "pypy")):
        return own
    names = ("python.exe",) if os.name == "nt" else (f"python{sys.version_info[0]}.{sys.version_info[1]}", "python3", "python")
    found = [os.path.join(sys.prefix, *folder, n) for folder in (("bin",), ("Scripts",), ()) for n in names]
    return next((path for path in found if os.path.isfile(path)), names[-1])


def run_now(root: str, wanted: str, wait: float = WAIT) -> dict[str, Any]:
    """Runs a task of the app in `root` and waits for its end, but not for ever."""
    # The id goes in a file and the result comes back in it: a name can have characters that a command line can't
    path = None
    try:
        folder = private_temp("task-runs")
        _remove_old(folder)
        path = os.path.join(folder, f"{os.getpid()}-{secrets.token_hex(12)}.json")
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE), "w", encoding="utf-8") as fh:
            json.dump({"id": wanted}, fh)
        env = {**os.environ, "PYTHONPATH": os.pathsep.join(p for p in (PACKAGE_ROOT, os.environ.get("PYTHONPATH", "")) if p)}
        # In a group of its own, so that what it does to its group doesn't reach the server, and without the server's open
        # sockets: Python hands on none. What the task prints is for the server's log.
        process = subprocess.Popen(
            [python(), "-m", "lyn", "schedule:run", root, f"--studio={path}"],
            env=env, stdin=subprocess.DEVNULL, stdout=2, start_new_session=True,
        )  # fmt: skip
    except OSError as exc:
        _remove(path)
        return _failed(_masking.message(f"The task's process can't be started: {exc}"))
    try:
        code = process.wait(timeout=wait)
    except subprocess.TimeoutExpired:
        threading.Thread(target=_see_it_end, args=(process, path), name="lyn-task-run", daemon=True).start()
        return {"ok": True, "status": "running", "durationMs": None, "error": None}
    there = os.path.exists(path)
    result = _taken_back(path)
    if "status" not in result and not there:
        return _failed("The task's result is gone: did the task remove temporary files that aren't its own?")
    if "status" in result:
        return {"ok": result["status"] == "ran", **{k: result.get(k) for k in ("status", "durationMs", "error")}}
    if code >= 0:
        return _failed(f"The task ended its process (exit code {code})")
    return _failed(f"The task ended its process ({_signal(-code)})")


def _remove_old(folder: str) -> None:
    """What a server left that ended before its task did, and the locks of apps that are gone."""
    for name in os.listdir(folder):
        path = os.path.join(folder, name)
        try:
            age = time.time() - os.path.getmtime(path)
            if name.endswith((".json", ".lock")) and (age > 7 * 86_400 or (age > 60 and not _is_waited_for(name))):
                _remove(path)
        except OSError:
            pass  # another process has removed it just now


def _is_waited_for(name: str) -> bool:
    """Whether the server that made this request (its process id begins the name) is still there."""
    pid = name.partition("-")[0]
    if name.endswith(".lock") or not pid.isdecimal() or os.name == "nt":  # (os.kill() ends a process on Windows)
        return True
    try:
        os.kill(int(pid), 0)
    except (ProcessLookupError, OverflowError):
        return False
    except OSError:
        pass  # another account's: the number was given again
    return True


def _signal(number: int) -> str:
    try:
        return signal.Signals(number).name
    except ValueError:
        return f"signal {number}"


def _see_it_end(process: subprocess.Popen[bytes], path: str) -> None:
    process.wait()
    _taken_back(path)


def _taken_back(path: str) -> dict[str, Any]:
    """The answer of a process that has ended, whose file goes. When it died with the lock against overlapping, the lock
    goes too: the cache would keep it for a day."""
    result = _read(path)
    _remove(path)
    lock, mark = result.get("lock"), result.get("mark")
    if "status" not in result and isinstance(lock, str):
        from .cache import Cache

        try:
            Cache.forget_if(lock, mark)  # (only that run's: it may have ended by itself, and be another one's now)
        except Exception:
            log.exception("the lock %s of a task whose process died can't be given back", lock)
    return result


def child(root: str, path: str) -> None:
    """What the process of run_now() does, after the app's bootstrap file has registered the tasks."""
    task = find(str(_read(path).get("id")))
    if task is None:
        _answer(path, _failed("`lynpy schedule:run` doesn't know this task: register it in the file that \"bootstrap\" in lyn.json names"))
        return
    # One Run now of a task at a time, also of a task that may overlap: a second click is a mistake
    name = hashlib.sha1(f"{os.path.realpath(root)}\n{_read(path)['id']}".encode("utf-8")).hexdigest()
    lock = os.path.join(private_temp("task-runs"), name + ".lock")
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, FILE_MODE)
    try:
        os.utime(lock)  # in use: run_now() removes old ones
        if not try_lock(fd):
            _answer(path, {"status": "skipped", "durationMs": None, "error": STILL_RUNNING})
            return
        try:
            result = Schedule.run_task(
                task, datetime.now(), locked=lambda name, mark: _answer(path, {"lock": name, "mark": mark}), release=lambda: unlock(fd)
            )
            if result["status"] == "skipped":
                result["error"] = STILL_RUNNING
            elif result["status"] == "failed":
                result["error"] = ActivityStore.reason(result["error"])
            _answer(path, result)
        finally:
            unlock(fd)
    finally:
        os.close(fd)


def _read(path: str) -> dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _answer(path: str, result: dict[str, Any]) -> None:
    try:
        with open(path, "r+", encoding="utf-8") as fh:  # (not made again when Studio's process is gone and it was deleted)
            fh.truncate(0)
            json.dump(result, fh)
    except OSError:
        pass


def _remove(path: str | None) -> None:
    try:
        if path is not None:
            os.remove(path)
    except OSError:
        pass
