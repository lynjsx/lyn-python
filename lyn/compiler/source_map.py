"""Where compiled browser code came from, for breakpoints in the .lynpy file.

PyToJs starts each statement with a mark, "\\x01" line "\\x02", and ends a function's body with an empty one. Pages of the
dev server get the code with every mark as the start of a new line, and an inline source map that says which line of the
.lynpy file it is (debug_code). So a statement of a handler is never on a line with code that runs while the page loads,
where a breakpoint would stop instead. All other output is without the marks (strip). Strings in generated code are
written with json.dumps, which escapes control characters, so a mark can't be anything else.

The map has the file's address and no source text: that would put the code of server functions in the page.
"""

from __future__ import annotations

import base64
import json
import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import quote

_MARK_RE = re.compile(r"\x01(\d*)\x02")
_BASE64 = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"

# The end of the code that belongs to a line of the file
END = "\x01\x02"


def mark(node: Any) -> str:
    return f"\x01{getattr(node, 'lineno', '')}\x02"


def strip(js: str) -> str:
    return _MARK_RE.sub("", js)


def vlq(n: int) -> str:
    """A number in base64 VLQ, as source maps write them."""
    v = (-n << 1) | 1 if n < 0 else n << 1
    out = ""
    while True:
        digit, v = v & 31, v >> 5
        out += _BASE64[digit | 32 if v else digit]
        if not v:
            return out


def script_url(file: str, root: str | None, part: str = "") -> str:
    """The name the browser's tools give the compiled code: lyn:///ui/pages/index.lynpy.js"""
    path = os.path.basename(file)
    if root:
        try:
            path = os.path.relpath(file, root).replace(os.sep, "/")
        except ValueError:  # (another drive)
            pass
    return "lyn:///" + quote(path + (f".{part}" if part else "") + ".js")


def debug_code(marked: str, file: str, url: str) -> str:
    """The marked code of `file` as a script of its own, with its source map."""
    pieces = _MARK_RE.split(marked)  # text, line, text, line, ...
    lines = [pieces[0]]
    mappings = [""] * (pieces[0].count("\n") + 1)
    previous = 0
    for at, text in zip(pieces[1::2], pieces[2::2]):
        lines.append(text)
        if at:
            line = int(at) - 1
            mappings.append("AA" + vlq(line - previous) + "A")
            previous = line
        else:
            mappings.append("")
        mappings += [""] * text.count("\n")
    source_map = {
        "version": 3,
        "file": url,
        "sources": [Path(os.path.abspath(file)).as_uri()],
        "names": [],
        "mappings": ";".join(mappings),
    }
    data = base64.b64encode(json.dumps(source_map, separators=(",", ":")).encode("utf-8")).decode("ascii")
    code = "\n".join(lines)
    return f"{code}\n//# sourceURL={url}\n//# sourceMappingURL=data:application/json;charset=utf-8;base64,{data}"


__all__ = ["END", "debug_code", "mark", "script_url", "strip", "vlq"]
