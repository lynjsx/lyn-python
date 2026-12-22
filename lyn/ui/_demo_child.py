"""The process that runs a UI component's demo for Lyn Studio: started by lyn/ui/studio.py, never imported.

    python -I -B _demo_child.py <folder that holds the lyn package> <the demo's own folder>

A demo is somebody else's code. This process has none of the app's environment, a time and memory limit, and a folder
of its own; the hook of `_confine` keeps the demo from opening other files, the network and other programs. (An audit hook is no
sandbox against code written to break out of it: a demo is still code you run, and it runs only when asked for.) The answer is one line of JSON on the standard output: {"html"} or {"error"}.
"""

from __future__ import annotations

import html
import json
import os
import re
import sys
from typing import Any, Callable

SECONDS = 10
_REFUSED = (
    "socket.connect", "socket.bind", "socket.getaddrinfo", "socket.sendto", "subprocess.Popen", "os.system", "os.exec",
    "os.posix_spawn", "os.spawn", "os.fork", "os.forkpty", "os.kill", "os.killpg", "os.startfile", "pty.spawn",
    "ctypes.dlopen", "ctypes.dlsym", "ctypes.cdata", "webbrowser.open", "os.putenv",
)  # fmt: skip
_NEW_FILES = ("os.mkdir", "os.remove", "os.rename", "os.rmdir", "os.link", "os.symlink", "os.chmod", "os.chown", "os.truncate",
              "shutil.rmtree", "shutil.move", "sqlite3.connect")  # fmt: skip


def _limits() -> None:
    try:
        import resource
    except ImportError:  # Windows
        return
    wanted = [(resource.RLIMIT_CPU, SECONDS), (resource.RLIMIT_FSIZE, 16 << 20), (resource.RLIMIT_CORE, 0)]
    if sys.platform.startswith("linux"):
        wanted.append((resource.RLIMIT_AS, 1 << 30))
    for what, most in wanted:
        try:
            resource.setrlimit(what, (most, most))
        except (OSError, ValueError):
            pass


def _confine(own: str, package: str, *more: str) -> Callable[[str, tuple[Any, ...]], None]:
    """The audit hook under which this process reads its own folder, Python's libraries, Lyn and the folders in `more`,
    writes its own folder only, and neither talks to the network nor starts programs."""
    here = os.path.realpath(own)
    readable = [here, os.path.realpath(package), *(os.path.realpath(p) for p in {sys.prefix, sys.base_prefix, sys.exec_prefix})]
    readable += [os.path.realpath(p) for p in sys.path if p and os.path.basename(os.path.normpath(p)) != "lyn"]
    readable = [p for p in readable if p != os.path.dirname(os.path.realpath(package))] + ["/usr/share/zoneinfo", "/dev/null", "/dev/urandom"]
    readable += [os.path.realpath(p) for p in more]

    def inside(path: Any, folders: list[str]) -> bool:
        if isinstance(path, int):
            return True  # a file this process has open already
        real = os.path.realpath(os.fsdecode(path) if path else ".")
        return any(real == f or real.startswith(f.rstrip(os.sep) + os.sep) for f in folders)

    def hook(event: str, args: tuple[Any, ...]) -> None:
        if event in _REFUSED or event.startswith("os.spawn"):
            raise PermissionError(f"A demo can't use {event}")
        if event == "open":
            path, mode, flags = args
            writes = bool(set(str(mode or "")) & set("wax+")) if mode else bool((flags or 0) & (os.O_WRONLY | os.O_RDWR | os.O_CREAT))
            if not inside(path, [here] if writes else readable):
                raise PermissionError(f"A demo can't open {os.path.basename(os.fsdecode(path))}")
        elif event in ("os.listdir", "os.scandir") and not inside(args[0], readable):
            raise PermissionError("A demo can't list other folders")
        elif event in _NEW_FILES and any(isinstance(a, (str, bytes, os.PathLike)) and not inside(a, [here]) for a in args[:2]):
            raise PermissionError("A demo can't change files outside its folder")

    return hook


def _render(folder: str) -> str:
    from lyn.http.app import App
    from lyn.http.request import Request

    app = App.from_config(folder)
    if "Demo" not in app.project.components:
        raise LookupError("The demo file has no Demo() component")
    res = app.handle(Request.build(method="GET", path="/demo", headers={"host": "127.0.0.1"}))
    if res.status != 200:
        shown = re.search(r"<pre[^>]*>(.*?)</pre>", res.body_string, re.S)
        text = html.unescape(re.sub(r"<[^>]+>", "", shown.group(1) if shown else res.body_string)).strip()
        raise RuntimeError(f"The demo failed to render (HTTP {res.status}): {text[:500]}")
    return res.body_string


def main(root: str, folder: str) -> None:
    # What the demo prints must not get into the answer
    answer = os.dup(1)
    null = os.open(os.devnull, os.O_WRONLY)
    os.dup2(null, 1)
    os.dup2(null, 2)
    _limits()
    sys.path.insert(0, root)
    import lyn.http.app  # noqa: F401 (before the folder of an app that vendors lyn stops being readable)
    from lyn.runtime.browser_runtime import DIST_DIR  # in a checkout of Lyn it isn't in the package's folder

    sys.addaudithook(_confine(folder, os.path.join(root, "lyn"), DIST_DIR))  # stays for good
    try:
        out = {"html": _render(folder)}
    except BaseException as exc:
        out = {"error": (f"{exc}" or type(exc).__name__).replace(folder + os.sep, "")}
    data = json.dumps(out).encode("ascii")
    while data:
        data = data[os.write(answer, data) :]


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
