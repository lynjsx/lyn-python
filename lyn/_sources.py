"""The names of Lyn's source files. card.lynpy and card.lpy are the same kind of file: a project may use either
extension, or both side by side. "extension" in lyn.json says which one the generators write."""

from __future__ import annotations

import os
from typing import Iterable

# The extensions a source file may have, the default first
EXTENSIONS = ("lynpy", "lpy")
# Folders nobody's source files are in
SKIPPED = frozenset({".lyn-cache", "__pycache__", "data", ".git", "node_modules", ".venv", "venv"})


def extension(path: str) -> str:
    """The extension of a source file without its dot, or "" for another file (Card.lynpy.txt, .lpy, Card.lpy~)."""
    name, dot, ext = os.path.basename(path).rpartition(".")
    return ext if name and dot and ext in EXTENSIONS else ""


def stem(path: str) -> str:
    """The path without a source file's extension: ui/pages/index.lpy -> ui/pages/index."""
    ext = extension(path)
    return path[: -len(ext) - 1] if ext else path


def target(folder: str, name: str, ext: str = EXTENSIONS[0]) -> str:
    """Where a generator writes `name` in a folder: the file that is there with either extension (a component never
    gets a second file beside its first), else a new one with `ext`."""
    path = os.path.join(folder, name)
    return next((f"{path}.{e}" for e in EXTENSIONS if os.path.lexists(f"{path}.{e}")), f"{path}.{ext}")


def discover(folders: Iterable[str], cache_path: str = "") -> list[str]:
    """The source files in these folders."""
    found: list[str] = []
    for folder in folders:
        for dirpath, dirnames, filenames in os.walk(folder):
            dirnames[:] = [d for d in sorted(dirnames) if d not in SKIPPED and os.path.abspath(os.path.join(dirpath, d)) != cache_path]
            paths = (os.path.abspath(os.path.join(dirpath, f)) for f in sorted(filenames) if extension(f))
            found += (p for p in paths if os.path.isfile(p))  # (not a link to nowhere, as Emacs' locks are)
    return list(dict.fromkeys(found))
