"""Renders a UI component's demo for Lyn Studio (lyn/studio_api.py, `ui/remote/demo`).

Demos run component code: the page is served with a CSP `sandbox` that gives the demo an opaque origin, so its
scripts run but can't call Studio's API or the app.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
import threading

from ..http.request import Request
from ..runtime.browser_runtime import BrowserRuntime
from .kit import EXTENSION, UiError, UiKit

DEMOS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "demos")

_render_lock = threading.Lock()
_SCRIPT_SRC_RE = re.compile(r'<script src="[^"]*/([a-z]+)\.js"></script>')


def builtin_demo_source(name: str) -> str | None:
    path = os.path.join(DEMOS_DIR, UiKit.find(name)["name"] + EXTENSION)
    if not os.path.isfile(path):
        return None
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


def render_demo(component_name: str, component_source: str, demo_source: str) -> str:
    """Renders `Demo()` from demo_source, next to the component, as a complete HTML page with the runtime inline."""
    from ..http.app import App  # imported here: lyn.http imports Studio, which imports this module

    name = UiKit.sanitize_name(component_name)
    tmp = tempfile.mkdtemp(prefix="lyn-ui-demo-")
    try:
        os.makedirs(os.path.join(tmp, "ui", "components"))
        os.makedirs(os.path.join(tmp, "ui", "pages"))
        with open(os.path.join(tmp, "lyn.json"), "w", encoding="utf-8") as fh:
            json.dump({"sources": ["ui"], "pages": "ui/pages", "navigation": "mpa", "studio": False}, fh)
        with open(os.path.join(tmp, "ui", "components", name + EXTENSION), "w", encoding="utf-8") as fh:
            fh.write(component_source)
        # A page's component is named after its file: Demo() in demo.lynpy is the page at /demo.
        with open(os.path.join(tmp, "ui", "pages", "demo" + EXTENSION), "w", encoding="utf-8") as fh:
            fh.write(demo_source)
        # Page state is per thread; one demo at a time keeps two renders from mixing theirs.
        with _render_lock:
            app = App.from_config(tmp)
            if "Demo" not in app.project.components:
                raise UiError("The demo file has no Demo() component")
            res = app.handle(Request.build(method="GET", path="/demo", headers={"host": "127.0.0.1"}))
        html = res.body_string
        if res.status != 200:
            raise UiError(f"The demo failed to render (HTTP {res.status}): {html[:300]}")
    finally:
        # The app put its root on the import path. Left there, whoever creates that folder again (in a shared /tmp)
        # would decide what this process imports next.
        while tmp in sys.path:
            sys.path.remove(tmp)
        shutil.rmtree(tmp, ignore_errors=True)

    def inline(m: re.Match[str]) -> str:
        js = BrowserRuntime.asset_content(m.group(1) + ".js")
        return "<script>" + js.replace("</script", "<\\/script") + "</script>" if js else ""

    html = _SCRIPT_SRC_RE.sub(inline, html)
    html = re.sub(r'<meta name="csrf-token"[^>]*>\n?', "", html)
    return html.replace("<body>", '<body style="margin:0;padding:16px;background:#f8fafc;font-family:ui-sans-serif,system-ui,sans-serif">', 1)
