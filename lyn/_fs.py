"""Private file helpers: files the framework persists (cache, queue jobs, storage) are 0600 in 0700 folders."""

from __future__ import annotations

import os

FILE_MODE = 0o600
DIR_MODE = 0o700


def make_private_dir(path: str, mode: int = DIR_MODE) -> None:
    """Creates `path` (and its parents) with `mode`; an existing folder is left as it is."""
    os.makedirs(path, mode=mode, exist_ok=True)


def write_private(path: str, data: bytes | str, mode: int = FILE_MODE) -> None:
    """Writes `data` to `path`, creating the file with `mode` (an existing file keeps its mode)."""
    raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "wb") as fh:
        fh.write(raw)
