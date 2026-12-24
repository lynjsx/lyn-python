"""What `lynpy clear` deletes.

lyn.json's "cache" can name any folder, also one with the app or with somebody else's files in it: a folder that holds
something of the app is refused, one named .lyn-cache goes whole, and of any other only the files that Lyn makes there.
Links are removed, never followed.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator
from typing import Any

from .config import Config, ConfigError
from .errors import LynError

NAME = ".lyn-cache"
# What `lynpy cache` writes (Project.write_cache)
COMPILED = re.compile(r".+\.[0-9a-f]{12}\.(?:py|js)", re.DOTALL)
# The names Lyn gives files, by folder, the innermost first. An app can have a compiled/ or studio/ too: what has another
# name stays.
OURS = {
    "compiled": COMPILED,
    "studio/mail": re.compile(r"\d{16}-[0-9a-f]{8}\.json|[0-9a-f]{12}\.tmp"),
    "studio/runs": re.compile(r"\d{16}-[0-9a-f]{8}-[0-9a-f]{40}\.run"),
    "studio": re.compile(r"on\.json|schedule\.json|schedule\.lock|[0-9a-f]{12}\.tmp"),
    "": re.compile(r"remote-ui-[0-9a-f]{64}\.json"),
}


def clear(config: Config) -> None:
    """Raises ConfigError when nothing was deleted, and LynError when something couldn't be."""
    path = config.cache_path
    try:
        real = os.path.realpath(path, strict=True)
    except (FileNotFoundError, ValueError):  # (ValueError: a name that no file can have)
        return
    except OSError as exc:
        raise LynError(f"Can't read the cache folder {_shown(path)}: {exc.strerror}") from exc
    held = _held_by(real, config)
    if held:
        raise _refusal(config, f"holds {held}")
    if not os.path.isdir(real):
        raise _refusal(config, "isn't a folder")

    stuck: list[str] = []
    if os.path.basename(real) == NAME:
        for name in _children(real, stuck):
            _delete_tree(os.path.join(real, name), stuck)
    else:
        for folder, names in OURS.items():
            _delete_ours(real, folder, names, stuck)
    # A link stays, and so does the folder it leads to
    if not os.path.islink(path) and not stuck and not os.listdir(real):
        _delete(real, stuck)
    if stuck:
        raise LynError(f"Couldn't delete {_shown(', '.join(stuck))}")


def _shown(text: Any) -> str:
    return str(text) if str(text).isprintable() else json.dumps(str(text))


def _refusal(config: Config, why: str) -> ConfigError:
    return ConfigError(f'lyn.json\'s "cache" is {_shown(config.cache_dir)}, which {why}: nothing was deleted')


def _held_by(folder: str, config: Config) -> str | None:
    """What of the app is in this folder, or is this folder; None when nothing is."""
    root = os.path.abspath(config.root)
    if _holds(folder, root):
        return "the app itself"
    own = [*config.source_paths, config.pages_path, config.components_path, config.public_path, config.migrations_path, config.database_path]
    own += [os.path.join(root, name) for name in ("app", "storage", "lyn.json", ".git")]
    for thing in own:
        if thing and _holds(folder, thing):
            return f"the app's {_shown(thing.removeprefix(root + os.sep).replace(os.sep, '/'))}"
    return None


def _holds(folder: str, thing: str) -> bool:
    """Whether `thing` is this folder or lies in it, as written or with links resolved. The file system compares, so upper
    and lower case count where they do there. A thing that doesn't exist yet counts by the folders above it that do."""
    return any(os.path.exists(path) and any(os.path.samefile(folder, real) for real in _above(os.path.realpath(path))) for path in _above(thing))


def _above(path: str) -> Iterator[str]:
    yield path
    while os.path.dirname(path) != path:
        path = os.path.dirname(path)
        yield path


def _children(folder: str, stuck: list[str]) -> list[str]:
    try:
        return os.listdir(folder)
    except OSError:
        stuck.append(folder)
        return []


def _is_folder(path: str) -> bool:
    return os.path.isdir(path) and not os.path.islink(path)


def _delete_ours(top: str, folder: str, names: re.Pattern[str], stuck: list[str]) -> None:
    inside = top
    for part in filter(None, folder.split("/")):
        inside = os.path.join(inside, part)
        if not _is_folder(inside):  # (Lyn makes no links)
            return
    for name in _children(inside, stuck):
        if names.fullmatch(name) and not _is_folder(os.path.join(inside, name)):
            _delete(os.path.join(inside, name), stuck)
    if inside != top and not _children(inside, stuck):
        _delete(inside, stuck)


def _delete_tree(path: str, stuck: list[str]) -> None:
    """A file, a link, or a folder with all that is in it."""
    before = len(stuck)
    if _is_folder(path):
        for name in _children(path, stuck):
            _delete_tree(os.path.join(path, name), stuck)
    if len(stuck) == before:
        _delete(path, stuck)


def _delete(path: str, stuck: list[str]) -> None:
    try:
        if _is_folder(path):
            os.rmdir(path)
        else:
            os.unlink(path)
    except FileNotFoundError:
        pass
    except OSError:
        if path not in stuck:
            stuck.append(path)
