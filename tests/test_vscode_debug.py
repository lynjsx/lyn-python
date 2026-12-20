"""Breakpoints: the source maps of dev pages, `lynpy serve --reuse`, and the .vscode files `lynpy new` writes."""

from __future__ import annotations

import base64
import http.server
import json
import os
import pdb
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lyn.compiler.file_compiler import FileCompiler
from lyn.http.app import App
from lyn.http.dev_server import DevServer
from lyn.scaffold import new_project
from test_conditions import NODE, _Case
from test_feedback1_security import call

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
PAGE = """import os

def secret_rows():
    return os.environ.get("SECRET_TABLE")

def label(n):
    text = str(n)
    return text + "!"

def Row(n):
    shown = n * 2
    return <li>{shown}</li>

def Index():
    count = state(0)
    note = state("")

    def add(e):
        step = 1
        if count > 5:
            step = 2
        elif count > 3:
            step = 3
        for i in range(step):
            count = count + 1

    return (
        <main>
            <button id="b" onClick={add}>{label(count)}</button>
            <i id="c" onClick={lambda: (
                (count := 0),
                (note := "reset"),
            )}>{note}</i>
            <ul>{[<Row n={i} /> for i in range(count)]}</ul>
        </main>
    )
"""
VLQ = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"


def decode(script: str) -> tuple[dict[str, Any], list[tuple[int, str]]]:
    """The source map of a script, and (line in the source, the generated line) for each mapped line."""
    source_map = json.loads(base64.b64decode(re.search(r"base64,(\S+)$", script).group(1)))  # type: ignore[union-attr]
    out, line = [], 0
    generated = script.split("\n")
    for i, segments in enumerate(source_map["mappings"].split(";")):
        for segment in filter(None, segments.split(",")):
            fields, value, shift = [], 0, 0
            for c in segment:
                digit = VLQ.index(c)
                value |= (digit & 31) << shift
                shift += 5
                if not digit & 32:
                    fields.append(-(value >> 1) if value & 1 else value >> 1)
                    value = shift = 0
            line += fields[2]
            out.append((line + 1, generated[i]))
    return source_map, out


class SourceMapTest(_Case):
    def setUp(self) -> None:
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.file = os.path.join(self.root, "ui", "pages", "index.lynpy")
        os.makedirs(os.path.dirname(self.file))
        Path(self.file).write_text(PAGE, encoding="utf-8")

    def scripts(self, hot: bool) -> list[str]:
        html = call(App.from_config(self.root, hot=hot), "GET", "/", {"accept": "text/html"}).body_string
        return re.findall(r"<script data-lyn-components>(.*?)</script>", html, re.S)

    def test_a_statement_has_a_line_of_its_own(self) -> None:
        (script,) = (s for s in self.scripts(True) if "lyn:///ui/pages/index.lynpy.js" in s)
        source_map, lines = decode(script)
        self.assertEqual(source_map["sources"], [Path(self.file).as_uri()])
        source = PAGE.split("\n")
        for text, js in {
            "step = 1": "step = 1", "if count > 5:": "if (", "step = 2": "step = 2", "elif count > 3:": "if (",
            "for i in range(step):": "for (", "count = count + 1": "s.count = ", "(count := 0),": "s.count = 0",
            '(note := "reset"),': "s.note = ", "text = str(n)": "text = ", 'return text + "!"': "return ",
        }.items():
            line = next(i for i, s in enumerate(source, 1) if s.strip() == text)
            found = [g for at, g in lines if at == line]
            self.assertTrue(found, text)
            for generated in found:
                self.assertTrue(generated.lstrip("(").startswith(js), (text, generated))
                for of_the_page in ("register", "events:", "texts:", "el:", "__lyn.guard"):
                    self.assertNotIn(of_the_page, generated)

    def test_a_component_rendered_by_the_browser(self) -> None:
        (script,) = (s for s in self.scripts(True) if "lyn:///ui/pages/index.lynpy.Row.js" in s)
        self.assertIn(PAGE.split("\n").index("    shown = n * 2") + 1, [line for line, _ in decode(script)[0:2][1]])

    def test_the_map_has_no_source_text(self) -> None:
        for script in self.scripts(True):
            if "sourceMappingURL" in script:
                self.assertNotIn("sourcesContent", decode(script)[0])
            self.assertNotIn("SECRET_TABLE", script)

    def test_other_pages_have_no_map(self) -> None:
        cf = FileCompiler.compile_file(self.file)
        (script,) = self.scripts(False)
        self.assertTrue(script.endswith(cf.js_code))
        for js in (script, cf.js_code, *cf.component_js.values(), cf.browser_components["Row"]["js"]):
            for part in ("sourceMappingURL", "sourceURL", "\x01", "\x02", self.root):
                self.assertNotIn(part, js)
        # The dev page has the same code, with other line ends
        dev = "".join(re.sub(r"\n//# source.*", "", s) for s in self.scripts(True) if "sourceURL=lyn:///ui/pages/index.lynpy.js" in s)
        self.assertEqual(dev.replace("\n", ""), cf.js_code.replace("\n", ""))

    @unittest.skipIf(NODE is None, "node not installed")
    def test_the_dev_page_works(self) -> None:
        steps = self.drive(App.from_config(self.root, hot=True), "", ["b", "b", "c"])
        self.assertIn("2!", steps[2]["html"])
        self.assertIn("reset", steps[3]["html"])

    def test_a_server_breakpoint_stops_in_the_lynpy_file(self) -> None:
        app = App.from_config(self.root, hot=True)
        seen = []

        class Debugger(pdb.Pdb):
            def user_line(self, frame: Any) -> None:
                if self.break_here(frame):
                    seen.append((frame.f_code.co_filename, frame.f_lineno, frame.f_locals.get("shown")))
                self.set_continue()

        debugger = Debugger(nosigint=True)
        line = PAGE.split("\n").index("    note = state(\"\")") + 1
        self.assertIsNone(debugger.set_break(self.file, line))
        previous = sys.gettrace()
        try:
            debugger.runcall(call, app, "GET", "/", {"accept": "text/html"})
        finally:
            debugger.clear_all_breaks()
            sys.settrace(previous)
        self.assertEqual({at[:2] for at in seen}, {(debugger.canonic(self.file), line)})


def lynpy(*args: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "PYTHONPATH": ROOT}
    return subprocess.run([sys.executable, "-m", "lyn", *args], capture_output=True, text=True, env=env, timeout=60)


class ReuseTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dirs = []
        for _ in range(2):
            root = tempfile.mkdtemp()
            self.addCleanup(shutil.rmtree, root, True)
            os.makedirs(os.path.join(root, "ui", "pages"))
            Path(root, "ui", "pages", "index.lynpy").write_text("def Index():\n    return <p>hi</p>\n", encoding="utf-8")
            self.dirs.append(root)

    def running(self, hot: bool) -> int:
        server = DevServer(App.from_config(self.dirs[0], hot=hot), port=0, quiet=True)
        server.start(background=True)
        self.addCleanup(server.stop)
        return server.port

    def refused(self, *args: str) -> None:
        out = lynpy("serve", *args)
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
        self.assertIn("is in use by another server", out.stderr)
        self.assertNotIn("listening", out.stdout)

    def test_the_dev_server_of_the_project(self) -> None:
        port = str(self.running(True))
        out = lynpy("serve", self.dirs[0], "--port", port, "--reuse")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertRegex(out.stdout, ends_pattern())
        self.refused(self.dirs[0], "--port", port)
        self.refused(self.dirs[1], "--port", port, "--reuse")

    def test_a_server_without_hot_reload(self) -> None:
        self.refused(self.dirs[0], "--port", str(self.running(False)), "--reuse")

    def test_another_program(self) -> None:
        server = http.server.HTTPServer(("127.0.0.1", 0), http.server.BaseHTTPRequestHandler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.refused(self.dirs[0], "--port", str(server.server_address[1]), "--reuse")

    def test_a_free_port(self) -> None:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        proc = subprocess.Popen(
            [sys.executable, "-m", "lyn", "serve", self.dirs[0], "--port", str(port), "--reuse"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, env={**os.environ, "PYTHONPATH": ROOT},
        )
        try:
            line = proc.stdout.readline()  # type: ignore[union-attr]
            self.assertRegex(line, ends_pattern())
            launch = json.loads(new_project("minimal", "")[".vscode/launch.json"])
            ready = launch["configurations"][0]["serverReadyAction"]["pattern"]
            self.assertEqual(re.search(ready, line).group(1), f"http://127.0.0.1:{port}")  # type: ignore[union-attr]
        finally:
            proc.terminate()
            proc.communicate(timeout=20)


def ends_pattern() -> str:
    tasks = json.loads(new_project("minimal", "")[".vscode/tasks.json"])
    return tasks["tasks"][0]["problemMatcher"]["background"]["endsPattern"]


class ScaffoldTest(unittest.TestCase):
    def test_the_files(self) -> None:
        for preset in ("minimal", "api", "saas"):
            files = new_project(preset, "1")
            launch, tasks, settings = (json.loads(files[f".vscode/{n}.json"]) for n in ("launch", "tasks", "settings"))
            self.assertIs(settings["debug.allowBreakpointsEverywhere"], True)
            configs = {c["name"]: c for c in launch["configurations"]}
            self.assertEqual(
                {name: c["type"] for name, c in configs.items()},
                {
                    "Lyn: full stack (server + browser)": "debugpy", "Lyn: server only": "debugpy",
                    "Lyn: browser only": "chrome", "Lyn: browser for full stack": "chrome",
                },
            )
            labels = [t["label"] for t in tasks["tasks"]]
            for c in configs.values():
                self.assertIn(c.get("preLaunchTask", labels[0]), labels)
                if "serverReadyAction" in c:
                    self.assertEqual(configs[c["serverReadyAction"]["name"]]["type"], "chrome")
            self.assertEqual(configs["Lyn: browser only"]["url"], "http://127.0.0.1:8080")

    def test_files_that_are_there_stay(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, ".vscode"))
            Path(root, ".vscode", "launch.json").write_text("{}", encoding="utf-8")
            self.assertEqual(lynpy("new", root).returncode, 0)
            self.assertEqual(Path(root, ".vscode", "launch.json").read_text(encoding="utf-8"), "{}")
            self.assertTrue(os.path.exists(os.path.join(root, ".vscode", "tasks.json")))

    def test_the_guide_shows_the_files(self) -> None:
        guide = Path(ROOT, "docs", "studio-lsp-testing.md").read_text(encoding="utf-8")
        shown = [json.loads(block) for block in re.findall(r"```json\n(.*?)```", guide.split("## Debug in VS Code")[1].split("\n## ")[0], re.S)]
        files = new_project("minimal", "")
        self.assertEqual(shown, [json.loads(files[f".vscode/{n}.json"]) for n in ("launch", "tasks", "settings")])


if __name__ == "__main__":
    unittest.main()
