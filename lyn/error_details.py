"""What an error nobody expected tells, and whom.

Its message, class, place, code and stack are for the developer: in development, for a visitor at this computer (the rule
Lyn Studio goes by, lyn/_net.py). `lynpy serve --host=0.0.0.0` and tunnels let others in too: they read what production
says, and the details are in the terminal. The errors an app raises for its visitors (RpcError and its kinds) aren't these.
"""

from __future__ import annotations

import os
import traceback
from html import escape
from typing import Any, NamedTuple

from . import _masking
from ._net import is_local_visitor
from .errors import CompileError

SAYS_NOTHING = "Internal Server Error"
_ELSEWHERE = "The details are in the terminal of the development server, and in a browser on the developer's own computer."
_AROUND = 5  # the lines of the source shown before and after


class _Frame(NamedTuple):
    file: str
    line: int
    name: str


def are_shown(config: Any, request: Any) -> bool:
    return config is not None and request is not None and bool(config.debug_enabled()) and is_local_visitor(request)


def fields(exc: BaseException, config: Any, request: Any) -> dict[str, Any]:
    """The error of a JSON answer: for the developer with its class and its place."""
    if not are_shown(config, request):
        return {"error": SAYS_NOTHING}
    out: dict[str, Any] = {"error": _masking.message(exc) or type(exc).__name__, "exception": type(exc).__name__}
    place = _place(exc, config.root)
    if place is not None:
        out.update(file=_shown_path(place.file, config.root), line=place.line)
    return out


def text(exc: BaseException, root: str) -> str:
    """The error in one line, for Studio's profiler."""
    place = _place(exc, root)
    where = f" ({_shown_path(place.file, root)}:{place.line})" if place is not None else ""
    return _masking.message(f"{_title(exc)}{where}")


def page(exc: BaseException, config: Any, request: Any) -> str:
    """The HTML of a 500. hmr.js shows the text of its <pre>, or of its body, over the page that is open."""
    if are_shown(config, request):
        body = (
            '<pre style="white-space:pre-wrap;font:14px/1.5 ui-monospace,SFMono-Regular,Menlo,monospace;padding:1.5rem;color:#b91c1c">'
            f"{escape(_told(exc, config.root))}</pre>"
        )
    elif config is not None and config.debug_enabled():
        body = f"<h1>Something went wrong</h1>\n<p>{_ELSEWHERE}</p>"
    else:
        body = f"<pre>{SAYS_NOTHING}</pre>"
    return f'<!DOCTYPE html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n<title>Lyn error</title>\n</head>\n<body>\n{body}\n</body>\n</html>\n'


def _title(exc: BaseException) -> str:
    kind = "Compile error" if isinstance(exc, CompileError) else type(exc).__name__
    said = str(exc)
    return f"{kind}: {said}" if said else kind


def _told(exc: BaseException, root: str) -> str:
    parts = [_masking.message(_title(exc))]
    place = _place(exc, root)
    if place is not None:
        parts.append(f"{_shown_path(place.file, root)}:{place.line}" + (f" in {place.name}" if place.name else ""))
        source = _source(place)
        if source:
            parts.append(_masking.secrets(source, sql=True))  # (sql: `password = form["password"]` says no password)
    if not isinstance(exc, CompileError):
        stack = [f"  {_shown_path(f.file, root)}:{f.line} {f.name}" for f in _frames(exc)]
        parts.append("Stack, the last call first\n" + "\n".join(reversed(stack[-40:])))
    return "\n\n".join(parts)


def _frames(exc: BaseException) -> list[_Frame]:
    return [_Frame(f.filename, f.lineno or 1, f.name) for f in traceback.extract_tb(exc.__traceback__)]


def _place(exc: BaseException, root: str) -> _Frame | None:
    """Where it happened: the last line of the app's own code that ran, or else the last of all."""
    if isinstance(exc, CompileError):
        return _Frame(exc.file, exc.line or 1, "") if exc.file else None
    frames = _frames(exc)
    own = [f for f in frames if _is_inside(f.file, root) and "site-packages" not in f.file]
    return (own or frames or [None])[-1]  # type: ignore[list-item]


def _is_inside(file: str, root: str) -> bool:
    return os.path.realpath(file).startswith(os.path.realpath(root).rstrip(os.sep) + os.sep)


def _shown_path(file: str, root: str) -> str:
    if _is_inside(file, root):
        return os.path.relpath(os.path.realpath(file), os.path.realpath(root)).replace(os.sep, "/")
    return file


def _source(place: _Frame) -> str:
    try:
        with open(place.file, encoding="utf-8", errors="replace") as fh:
            lines = fh.read().split("\n")
    except OSError:
        return ""
    first, last = max(1, place.line - _AROUND), min(len(lines), place.line + _AROUND)
    return "\n".join(f"{'>' if n == place.line else ' '} {n:>4} | {lines[n - 1]}".rstrip() for n in range(first, last + 1))
