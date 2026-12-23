"""Renders a UI component's demo for Lyn Studio (lyn/studio_api.py, `ui/remote/demo`).

Demos run component code, on the server and in the browser: the Python runs in a process of its own (_demo_child.py),
and the page is served with a CSP `sandbox` that gives the demo an opaque origin, so its scripts run but can't call
Studio's API or the app.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from contextlib import contextmanager
from typing import Iterable, Iterator

from ..runtime.browser_runtime import DIST_DIR, BrowserRuntime
from ._demo_child import NO_SANDBOX
from .kit import EXTENSION, UiError, UiKit

DEMOS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "demos")

DEMO_SECONDS = 10
DEMO_MAX_BYTES = 2_000_000

_runs: dict[str, tuple[threading.Lock, int]] = {}
_runs_lock = threading.Lock()
_SCRIPT_SRC_RE = re.compile(r'<script data-lyn-runtime src="[^"]*/([a-z]+)\.js(?:\?[^"]*)?"></script>')


def builtin_demo_source(name: str) -> str | None:
    path = os.path.join(DEMOS_DIR, UiKit.find(name)["name"] + EXTENSION)
    if not os.path.isfile(path):
        return None
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


def _demo_command(folder: str) -> list[str]:
    """What runs a demo of somebody else's in the system's sandbox; UiError where the system has none."""
    package = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    child = os.path.join(package, "ui", "_demo_child.py")
    sandbox = _mac_sandbox(folder)
    if not sandbox and not sys.platform.startswith("linux"):  # (Linux's own is set by the child, which says so if it can't)
        raise UiError(NO_SANDBOX)
    return [*sandbox, sys.executable, "-I", "-B", child, os.path.dirname(package), folder, DIST_DIR]


def _mac_sandbox(folder: str, platform: str = sys.platform, program: str = "/usr/bin/sandbox-exec") -> list[str]:
    """The start of the command that puts a demo in macOS's own sandbox; elsewhere nothing."""
    if platform != "darwin" or not os.access(program, os.X_OK):
        return []
    package = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    python = {os.path.realpath(p) for p in (sys.executable, os.path.join(sys.base_prefix, "Resources/Python.app/Contents/MacOS/Python"))}
    read = ["/System", "/usr", "/opt", "/Library/Apple", "/private/etc/localtime", "/private/var/db/timezone", "/dev", "/nix/store"]
    read += [os.path.realpath(p) for p in (sys.prefix, sys.base_prefix, sys.exec_prefix, package, DIST_DIR)]

    def each(kind: str, paths: Iterable[str]) -> str:
        return " ".join(f'({kind} "' + p.replace("\\", "\\\\").replace('"', '\\"') + '")' for p in sorted(set(paths)) if p != os.sep)

    return [program, "-p", f"""(version 1)
        (allow default)
        (deny network*)
        (deny process-fork)
        (deny process-exec*)
        (allow process-exec* {each("literal", python)})
        (deny file-write*)
        (allow file-write* (literal "/dev/null"))
        (deny file-read-data)
        (allow file-read-data (literal "/") {each("literal", [os.path.dirname(os.path.realpath(package))])} {each("subpath", [*read, folder])})
        (deny file-map-executable {each("subpath", [folder])})"""]


def _demo_env(folder: str) -> dict[str, str]:
    """The whole environment of a demo's process: nothing of the app's (its .env is in this one's)."""
    env = {"PATH": os.defpath, "HOME": folder, "TMPDIR": folder, "TEMP": folder, "TMP": folder, "LANG": "C.UTF-8", "TZ": "UTC"}
    if os.name == "nt" and "SYSTEMROOT" in os.environ:
        env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]  # Windows' Python doesn't start without it
    return env


def _kill_group(proc: subprocess.Popen[bytes]) -> None:
    """Ends the process and everything it started. (Before wait(): until then its number can't be another's.)"""
    try:
        if os.name == "nt":
            proc.kill()
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        pass


def _run_demo(folder: str) -> str:
    proc = subprocess.Popen(
        _demo_command(folder),
        cwd=folder,
        env=_demo_env(folder),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    got: list[bytes] = []

    def read() -> None:
        assert proc.stdout is not None
        got.append(proc.stdout.read(DEMO_MAX_BYTES + 1))

    reader = threading.Thread(target=read, daemon=True)
    try:
        reader.start()
        reader.join(DEMO_SECONDS)
        late = reader.is_alive()
    finally:
        _kill_group(proc)
        proc.wait()
        reader.join(1)
        if proc.stdout is not None and not reader.is_alive():
            proc.stdout.close()  # (it would wait for the reader, as long as something that left the group holds the pipe)
    if late:
        raise UiError(f"The demo took longer than {DEMO_SECONDS} seconds and was stopped")
    out = got[0] if got else b""
    if len(out) > DEMO_MAX_BYTES:
        raise UiError(f"The demo's page is bigger than {DEMO_MAX_BYTES // 1_000_000} MB")
    try:
        answer = json.loads(out)
    except ValueError:
        raise UiError("The demo's process ended without an answer") from None
    if not isinstance(answer, dict) or not isinstance(answer.get("html"), str):
        raise UiError(str(answer.get("error") if isinstance(answer, dict) else "The demo's process gave no page"))
    return answer["html"]


@contextmanager
def _one_run(key: str) -> Iterator[None]:
    """One run of a demo at a time: a second request for the same one waits for the first."""
    with _runs_lock:
        lock, waiting = _runs.get(key, (threading.Lock(), 0))
        _runs[key] = (lock, waiting + 1)
    try:
        if not lock.acquire(timeout=2 * DEMO_SECONDS):
            raise UiError("This demo is still running")
        try:
            yield
        finally:
            lock.release()
    finally:
        with _runs_lock:
            lock, waiting = _runs[key]
            if waiting > 1:
                _runs[key] = (lock, waiting - 1)
            else:
                del _runs[key]


def render_remote_demo(component_name: str, component_source: str, demo_source: str) -> str:
    """Renders `Demo()` from demo_source, next to the component, as a complete HTML page with the runtime inline.

    The code may be anybody's (a component from GitHub), so it runs in a process of its own (_demo_child.py): without
    this one's environment, in a temporary folder, for at most DEMO_SECONDS, after which the process and all it started
    are killed.
    """
    name = UiKit.sanitize_name(component_name)
    key = hashlib.sha256("\0".join((name, component_source, demo_source)).encode("utf-8", "replace")).hexdigest()
    with _one_run(key):
        tmp = os.path.realpath(tempfile.mkdtemp(prefix="lyn-ui-demo-"))
        try:
            files = {
                "lyn.json": json.dumps({"sources": ["ui"], "pages": "ui/pages", "navigation": "mpa", "studio": False, "debug": True}),
                os.path.join("ui", "components", name + EXTENSION): component_source,
                # A page's component is named after its file: Demo() in demo.lynpy is the page at /demo.
                os.path.join("ui", "pages", "demo" + EXTENSION): demo_source,
            }
            for rel, text in files.items():
                path = os.path.join(tmp, rel)
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "w", encoding="utf-8", newline="") as fh:
                    fh.write(text)
            html = _run_demo(tmp)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def inline(m: re.Match[str]) -> str:
        # In the page itself: the app may serve them at another address (assets_path), or to its own origin only
        js = BrowserRuntime.asset_content(m.group(1) + ".js") or ""
        return "<script data-lyn-runtime>" + js.replace("</script", "<\\/script") + "</script>"

    html = _SCRIPT_SRC_RE.sub(inline, html)
    html = re.sub(r'<meta name="csrf-token"[^>]*>\n?', "", html)
    return html.replace("<body>", '<body style="margin:0;padding:16px;background:#f8fafc;font-family:ui-sans-serif,system-ui,sans-serif">', 1)
