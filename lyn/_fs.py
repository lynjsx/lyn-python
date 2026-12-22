"""Private file helpers: files the framework persists (cache, queue jobs, storage) are 0600 in 0700 folders."""

from __future__ import annotations

import os
import secrets
import stat
import tempfile
import threading
from typing import Any

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]
try:
    import msvcrt  # Windows only
except ImportError:
    msvcrt = None  # type: ignore[assignment]

FILE_MODE = 0o600
DIR_MODE = 0o700


def make_private_dir(path: str, mode: int = DIR_MODE) -> None:
    """Creates `path` (and its parents) with `mode`; an existing folder is left as it is."""
    os.makedirs(path, mode=mode, exist_ok=True)


def is_private(path: str) -> bool:
    """Whether `path` is a folder of this account's, not a link, that no other account can look into or change. (On
    Windows, whose files have no such mode, whether it is a folder.)"""
    try:
        found = os.lstat(path)
    except OSError:
        return False
    if not stat.S_ISDIR(found.st_mode):
        return False
    return not hasattr(os, "geteuid") or (found.st_uid == os.geteuid() and not found.st_mode & 0o077)


def private_temp(name: str) -> str:
    """A folder of this account's own in the system's temporary one, the same for each of its processes. An OSError
    when somebody else has made it."""
    root = os.path.join(tempfile.gettempdir(), f"lyn-{os.geteuid() if hasattr(os, 'geteuid') else 'user'}")
    for path in (root, os.path.join(root, name)):
        try:
            os.mkdir(path, DIR_MODE)
        except FileExistsError:
            pass
        if not is_private(path):
            raise PermissionError(f"{path} can't be used: another account may have made it. Remove it, or set TMPDIR")
    return os.path.join(root, name)


# Windows' locks keep others from reading what they cover, so ours covers a byte that no file has
_LOCKED_BYTE = 1 << 30


def try_lock(fd: int, *, shared: bool = False) -> bool:
    """Takes the lock of an open file, or says at once that another process (or another open file of this one) has it.
    The system gives it back when the file is closed, or when the process dies. `shared`: only keeps out those who want
    it alone (on Windows there is no such lock)."""
    try:
        if fcntl is not None:
            fcntl.flock(fd, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
        else:
            os.lseek(fd, _LOCKED_BYTE, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    except OSError:
        return False
    return True


def unlock(fd: int) -> None:
    """Gives the lock back, also for a program that was started meanwhile and still has the file open."""
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_UN)
    else:
        os.lseek(fd, _LOCKED_BYTE, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)


def write_private(path: str, data: bytes | str, mode: int = FILE_MODE) -> None:
    """Replaces `path` with a file holding `data`, in one step: a reader in another thread or process gets the old
    content or the new, never half of it. A new file gets `mode`, an existing one keeps its own."""
    raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
    try:
        old = os.lstat(path)
        keep = stat.S_IMODE(old.st_mode) if stat.S_ISREG(old.st_mode) else None
    except FileNotFoundError:
        keep = None
    tmp = os.path.join(os.path.dirname(path), f".{secrets.token_hex(8)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), mode)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
        if keep is not None:
            os.chmod(tmp, keep)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


class FileLock:
    """A lock between threads and processes, on a file that stays in place: `with lock: ...`. Not reentrant.

    The file also holds a mark that `changed()` replaces, so a process can tell whether another one has written since
    it last looked. Windows has no `fcntl`: there the lock covers this process's threads only."""

    def __init__(self, path: str) -> None:
        self._path = path
        self._thread_lock = threading.Lock()
        self._fd: int | None = None

    def __enter__(self) -> FileLock:
        self._thread_lock.acquire()
        try:
            self._fd = os.open(self._path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), FILE_MODE)
            if fcntl is not None:
                fcntl.flock(self._fd, fcntl.LOCK_EX)
        except BaseException:
            self._release()
            raise
        return self

    def __exit__(self, *exc: Any) -> None:
        self._release()

    def _release(self) -> None:
        fd, self._fd = self._fd, None
        try:
            if fd is not None:
                os.close(fd)  # also ends the flock
        finally:
            self._thread_lock.release()

    def mark(self) -> bytes:
        assert self._fd is not None
        os.lseek(self._fd, 0, os.SEEK_SET)
        return os.read(self._fd, 32)

    def changed(self) -> bytes:
        assert self._fd is not None
        new = secrets.token_hex(16).encode("ascii")
        os.lseek(self._fd, 0, os.SEEK_SET)
        os.write(self._fd, new)
        return new
