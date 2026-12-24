"""What Lyn Studio keeps itself so that its Activity pages have something to show: the last mails, and the last run of
each scheduled task. In files in the cache folder (`.lyn-cache/studio`), because mail is mostly sent by `lynpy queue:work`
and tasks run in `lynpy schedule:work`, which are other processes than the dev server.

Mails hold sign-in and reset links and people's addresses, so nothing is kept unless all of this is so:

- it isn't production;
- `on.json` says so, for this machine and a time that isn't over. The dev server writes it when it starts, and each
  request that Studio answers makes it last 24 hours from then. A process without APP_ENV can't tell where it is, and a
  folder copied to a server would go on collecting mail there;
- the process is a server or one of the `lynpy` commands (`keep_in()`), not a test run.

Keeping never changes what the app does: every failure here is silent, and no lock is waited for longer than half a second.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import socket
import sys
import time
from dataclasses import dataclass
from email.header import decode_header, make_header
from email.utils import getaddresses
from typing import TYPE_CHECKING, Any, Iterable

from . import _masking
from ._fs import DIR_MODE, FILE_MODE, is_private, try_lock, unlock
from .env import Env

if TYPE_CHECKING:
    from .mail import Message
    from .schedule import ScheduledTask

SECONDS = 86_400
MAILS = 50
MAIL_BYTES = 8 * 1024 * 1024
BODY_BYTES = 256 * 1024
ITEMS = 100
DIED = "The task's process ended before it finished"

_OPTIONAL_TEXT = (str, type(None))
# What a kept mail must have to be shown, and its type
_MAIL: dict[str, Any] = {
    "sentAt": int, "from": _OPTIONAL_TEXT, "replyTo": _OPTIONAL_TEXT, "to": list, "cc": list, "bcc": list, "recipients": int,
    "subject": str, "transport": str, "status": str, "error": _OPTIONAL_TEXT, "text": _OPTIONAL_TEXT, "html": _OPTIONAL_TEXT,
    "cut": bool, "headers": list, "attachments": list,
}  # fmt: skip
_AT_RE = re.compile(r"[0-9]{16}-[0-9a-f]{8}")
_MARK_RE = re.compile(r"([0-9]{16}-[0-9a-f]{8})-([0-9a-f]{40})\.run")
_ADDRESS_HEADERS = ("from", "to", "cc", "bcc", "reply-to", "subject")


@dataclass
class Run:
    """A run that goes on: its file, which this process holds locked."""

    task: str
    at: str
    file: str
    fd: int


def in_tests() -> bool:
    """Whether this process runs tests: what they send isn't the app's mail."""
    script = os.path.basename(sys.argv[0]) if sys.argv else ""
    main = getattr(sys.modules.get("__main__"), "__spec__", None)
    runner = (getattr(main, "name", None) or script).split(".")[0]
    return (
        runner in ("unittest", "pytest", "py", "nose2")
        or any(name in os.environ for name in ("PYTEST_CURRENT_TEST", "PYTEST_XDIST_WORKER"))
        or (script == "manage.py" and sys.argv[1:2] == ["test"])
    )


class ActivityStore:
    _keep_in: ActivityStore | None = None

    def __init__(self, cache_dir: str) -> None:
        self.dir = os.path.join(cache_dir, "studio")

    @classmethod
    def keep_in(cls, cache_dir: str | None) -> None:
        """From now on this process keeps mails and runs in `cache_dir`, as long as keeping() finds that it may."""
        cls._keep_in = None if cache_dir is None or in_tests() else cls(cache_dir)

    @classmethod
    def keeping(cls) -> ActivityStore | None:
        """The store of this process, or None when it keeps nothing (which includes: any more)."""
        store = cls._keep_in
        if store is None or Env.is_production():
            return None
        on = _read(os.path.join(store.dir, "on.json"))
        if on is None or type(on.get("until")) is not int:
            return None
        if on["until"] <= time.time():
            store.clear_mails()  # nobody looks at them any more
            return None
        return store if on.get("machine") == socket.gethostname() and is_private(store.dir) else None

    def renew(self) -> None:
        """Says that Studio is in use here, for the next 24 hours."""
        if Env.is_production():
            return
        until = int(time.time()) + SECONDS
        path = os.path.join(self.dir, "on.json")
        on = _read(path) or {}
        if on.get("machine") == socket.gethostname() and type(on.get("until")) is int and abs(on["until"] - until) < 60:
            return  # (a page of Studio makes several requests)
        if self._folder():
            _write(path, {"machine": socket.gethostname(), "until": until})

    # --- mails --------------------------------------------------------------------------------------------------

    def add_mail(self, msg: Message, transport: str, status: str, at: float, error: object = None) -> None:
        """Keeps a message the mailer handed to its transport: `status` is sent, logged or failed."""
        try:
            folder = self._folder("mail")
            if folder is None:
                return
            to = [msg.to] if isinstance(msg.to, str) else list(msg.to)
            handed = msg.handed_over if msg.handed_over is not None else list(msg.headers.items())
            named: dict[str, list[str]] = {name: [] for name in _ADDRESS_HEADERS}
            headers = []
            for name, value in handed:
                if str(name).lower() in named:
                    named[str(name).lower()].append(str(value))
                elif len(headers) < ITEMS:
                    headers.append({"name": _masking.cut(str(name)), "value": _masking.cut(str(value))})
            cc, bcc = _addresses(named["cc"]), _addresses(named["bcc"])
            text, text_cut = _masking.start(str(msg.text or ""), BODY_BYTES)
            html, html_cut = _masking.start(str(msg.html or ""), BODY_BYTES)
            mail = {
                "sentAt": int(at),
                "from": next(iter(_addresses([msg.from_addr])), None),
                "replyTo": next(iter(_addresses(named["reply-to"])), None),
                "to": _addresses(to[:ITEMS]),
                "cc": cc[:ITEMS],
                "bcc": bcc[:ITEMS],
                "recipients": len(to) + len(cc) + len(bcc),
                "subject": _masking.cut(msg.subject),
                "transport": _masking.cut(transport),
                "status": status,
                "error": None if error is None else _masking.message(error) or "The mail wasn't sent",
                "text": text or None,
                "html": html or None,
                "cut": text_cut or html_cut,
                "headers": headers,
                "attachments": [],
            }
            _write(os.path.join(folder, _stamp(at) + ".json"), mail)
            self.prune_mails()
        except Exception:
            pass  # the mail is on its way all the same

    def mails(self) -> dict[str, dict[str, Any]]:
        """The kept mails by id, newest first, after those that are too old are gone."""
        out = {}
        for path in self.prune_mails():
            mail = _read(path)
            if mail is not None and all(isinstance(mail.get(key), kind) for key, kind in _MAIL.items()):
                out[os.path.basename(path)[: -len(".json")]] = mail  # (else not one that this version wrote)
        return out

    def clear_mails(self) -> None:
        folder = os.path.join(self.dir, "mail")
        for path in [*_files(folder), *_files(folder, ".tmp")]:
            _remove(path)

    def prune_mails(self) -> list[str]:
        """Removes what is past a limit; the files that stay, newest first."""
        folder = os.path.join(self.dir, "mail")
        for path in _files(folder, ".tmp"):
            if _changed(path) < time.time() - 60:
                _remove(path)  # of a process that died while it wrote
        keep: list[str] = []
        size = 0
        oldest = _stamp(time.time() - SECONDS, "")
        for path in reversed(_files(folder)):
            size += _size(path)
            if len(keep) >= MAILS or size > MAIL_BYTES or os.path.basename(path) < oldest:
                _remove(path)
            else:
                keep.append(path)
        return keep

    # --- runs ---------------------------------------------------------------------------------------------------

    def run_started(self, task: str) -> Run | None:
        """Notes that a task (its key) starts. The answer goes to run_ended(); it holds a lock that the system gives back
        when this process dies, so a run that never ends isn't taken for one that goes on."""
        try:
            folder = self._folder("runs")
            if folder is None:
                return None
            at = _stamp(time.time())
            path = os.path.join(folder, f"{at}-{task}.run")
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL, FILE_MODE)
        except OSError:
            return None
        try:
            if try_lock(fd):  # (not on a file system without locks)
                os.write(fd, b"1")  # empty: not locked yet
                return Run(task, at, path, fd)
        except OSError:
            pass  # the disk is full
        os.close(fd)
        _remove(path)
        return None

    def run_ended(self, run: Run | None, status: str, ms: float, error: object, tasks: Iterable[str]) -> None:
        """Notes how a run ended: ran or failed. `tasks`: the keys of all tasks there are; others are forgotten."""
        if run is None:
            return
        try:
            last = {"at": run.at, "status": status, "durationMs": round(ms, 2), "error": None if status == "ran" else self.reason(error)}
            self._remember({run.task: last}, set(tasks))
        except Exception:
            pass
        self.run_lost(run)
        _remove(run.file)

    @staticmethod
    def run_lost(run: Run | None) -> None:
        """Gives the lock back and leaves the file: the run counts as one whose process is gone."""
        if run is not None:
            try:
                unlock(run.fd)
            except OSError:
                pass  # (closing it does the same)
            os.close(run.fd)

    @staticmethod
    def reason(error: object) -> str:
        """Why a task failed, for Studio: its message without secrets, or that it has none."""
        return _masking.message("" if error is None else error) or "The task failed"

    def runs(self) -> dict[str, dict[str, Any]]:
        """`{"running": bool, "last": the last run that ended or None}` for each task with a known run, by its key."""
        going, dead, _files_of_dead = self._marks()
        out: dict[str, dict[str, Any]] = {}
        for task, run in _newest(self._last_runs(), dead).items():
            out[task] = {
                "running": False,
                "last": {"startedAt": int(run["at"][:16]) // 1_000_000, **{k: run[k] for k in ("status", "durationMs", "error")}},
            }
        for task in going:
            out.setdefault(task, {"last": None})["running"] = True
        return out

    @staticmethod
    def task_keys(tasks: Iterable[ScheduledTask]) -> list[str]:
        """A key for each task that stays the same when another one is added or moved: its name, and which one of that
        name."""
        seen: dict[str, int] = {}
        out = []
        for task in tasks:
            seen[task.name] = seen.get(task.name, 0) + 1
            out.append(hashlib.sha1(f"{_masking.valid(task.name)}\n{seen[task.name]}".encode("utf-8")).hexdigest())
        return out

    def _remember(self, runs: dict[str, dict[str, Any]], tasks: set[str]) -> None:
        fd = os.open(os.path.join(self.dir, "schedule.lock"), os.O_RDWR | os.O_CREAT, FILE_MODE)
        try:
            # By the clock: half a second is enough on a busy computer too, and the task isn't held up for longer
            till = time.monotonic() + 0.5
            while not try_lock(fd):
                if time.monotonic() >= till:
                    return
                time.sleep(0.005)
            _going, dead, files = self._marks()
            known = _newest(_newest(self._last_runs(), dead), runs)
            _write(os.path.join(self.dir, "schedule.json"), {k: v for k, v in known.items() if k in tasks})
            for path in files:
                _remove(path)
            unlock(fd)
        finally:
            os.close(fd)

    def _last_runs(self) -> dict[str, dict[str, Any]]:
        """By task key; what can't be read isn't there."""

        def is_run(run: Any) -> bool:
            return (
                isinstance(run, dict)
                and isinstance(run.get("at"), str)
                and _AT_RE.fullmatch(run["at"]) is not None
                and run.get("status") in ("ran", "failed")
                and type(run.get("durationMs", "")) in (int, float, type(None))
                and isinstance(run.get("error", 0), _OPTIONAL_TEXT)
            )

        return {k: v for k, v in (_read(os.path.join(self.dir, "schedule.json")) or {}).items() if is_run(v)}

    def _marks(self) -> tuple[list[str], dict[str, dict[str, Any]], list[str]]:
        """The runs that have a file: the tasks whose process still holds it; those whose process is gone, as their last
        run; and the files of these."""
        going: list[str] = []
        dead: dict[str, dict[str, Any]] = {}
        files: list[str] = []
        for path in _files(os.path.join(self.dir, "runs"), ".run"):
            m = _MARK_RE.fullmatch(os.path.basename(path))
            if m is None:
                continue
            try:
                fd = os.open(path, os.O_RDWR)
            except OSError:
                continue  # it ended just now
            try:
                if os.fstat(fd).st_size == 0:
                    continue  # it is about to be locked, and this must not be in the way
                if not try_lock(fd, shared=True):
                    going.append(m[2])
                elif os.path.exists(path):
                    dead[m[2]] = {"at": m[1], "status": "failed", "durationMs": None, "error": DIED}
                    files.append(path)
            finally:
                os.close(fd)
        return going, dead, files

    # --- files --------------------------------------------------------------------------------------------------

    def _folder(self, name: str = "") -> str | None:
        """A folder of the store that only this account can open, made if needed; None when there can't be one."""
        path = self.dir
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            for path in [self.dir, *([os.path.join(self.dir, name)] if name else [])]:
                try:
                    os.mkdir(path, DIR_MODE)
                except FileExistsError:
                    if not is_private(path) and not os.path.islink(path):
                        os.chmod(path, DIR_MODE)  # (fails when it is somebody else's)
                if not is_private(path):
                    return None
        except OSError:
            return None
        return path


def _addresses(values: list[str]) -> list[str]:
    """`Ann <ann@example.com>` or `ann@example.com` for each address, with the name as people read it."""
    out = []
    for name, email in getaddresses([str(v) for v in values]):
        try:
            name = str(make_header(decode_header(name)))
        except (ValueError, LookupError):
            pass  # as it is
        out.append(_masking.cut(f"{name} <{email}>" if name else email))
    return out


def _newest(runs: dict[str, dict[str, Any]], others: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Of each task the run that started last."""
    out = dict(runs)
    for task, run in others.items():
        if task not in out or run["at"] > out[task]["at"]:
            out[task] = run
    return out


def _stamp(at: float, end: str | None = None) -> str:
    """A name that sorts by time: 16 digits of microseconds, and something that no other has."""
    return f"{int(at * 1e6):016d}-{secrets.token_hex(4) if end is None else end}"


def _files(folder: str, end: str = ".json") -> list[str]:
    """The store's files in a folder, oldest first. ("cache" can be a folder where the app has a studio/ too.)"""
    try:
        return [os.path.join(folder, name) for name in sorted(os.listdir(folder)) if name.endswith(end) and (end == ".tmp" or re.match(r"\d{16}-", name))]
    except OSError:
        return []


def _remove(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


def _size(path: str) -> int:
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _changed(path: str) -> float:
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0.0


def _read(path: str) -> dict[str, Any] | None:
    try:
        with open(path, "rb") as fh:
            data = json.loads(fh.read())
    except (OSError, ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _write(path: str, data: dict[str, Any]) -> None:
    """Under another name first, so that nobody reads half of it; only this account can read it from its first byte.
    (Not _fs.write_private(): that one keeps the mode a file has, and raises.)"""
    new = os.path.join(os.path.dirname(path), secrets.token_hex(6) + ".tmp")
    try:
        fd = os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
        with os.fdopen(fd, "wb") as fh:
            fh.write(json.dumps(data, ensure_ascii=False).encode("utf-8"))
        os.replace(new, path)
    except OSError:
        _remove(new)
