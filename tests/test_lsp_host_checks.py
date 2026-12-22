"""`lynpy lsp` reports what Python itself says about a page: names nothing defines, and syntax Python rejects
(lyn/lsp/pycheck.py), at the .lynpy line, and nothing for a clean page."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import unittest
import warnings

from lyn.compiler.file_compiler import FileCompiler
from lyn.errors import CompileError
from lyn.lsp.pycheck import host_diagnostics
from lyn.lsp.server import LspServer

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
TASKBOARD = os.path.join(ROOT, "examples", "taskboard", "ui", "pages", "index.lynpy")

PAGE = '''from bootstrap import TaskBoardStore


def create_task(title: str):
    clean = validate({"title": str(title)}, {"title": "required"})
    return TaskBoardStore.create(clean["title"])


def Index():
    tasks = state([])
    draft = state("")

    def add(e):
        e.preventDefault()
        tasks = create_task(draft)
        draft = ""

    return (
        <form onSubmit={add}>
            <input value={draft} onInput={lambda e: (draft := e.target.value)} />
            <button disabled={len(draft.strip()) == 0}>Add</button>
            <ul>{[<li>{t["title"]}</li> for t in tasks]}</ul>
        </form>
    )
'''


def frame(obj: dict) -> bytes:
    raw = json.dumps(obj).encode("utf-8")
    return f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii") + raw


def read_frames(data: bytes) -> list[dict]:
    out = io.BytesIO(data)
    messages: list[dict] = []
    while True:
        hdr = out.readline()
        if not hdr:
            break
        length = int(hdr.split(b":", 1)[1].strip())
        out.readline()
        messages.append(json.loads(out.read(length).decode("utf-8")))
    return messages


def session(text: str, uri: str = "file:///app/ui/pages/index.lynpy") -> bytes:
    return b"".join(
        [
            frame({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
            frame({"jsonrpc": "2.0", "method": "initialized", "params": {}}),
            frame({"jsonrpc": "2.0", "method": "textDocument/didOpen", "params": {"textDocument": {"uri": uri, "languageId": "lynpy", "version": 1, "text": text}}}),
            frame({"jsonrpc": "2.0", "id": 2, "method": "shutdown"}),
            frame({"jsonrpc": "2.0", "method": "exit"}),
        ]
    )


def lsp_diagnostics(text: str) -> list[dict]:
    """The diagnostics the server publishes for a page sent with didOpen (the editor's text, not the disk's)."""
    out = io.BytesIO()
    LspServer(inp=io.BytesIO(session(text)), out=out).run()
    published = [m for m in read_frames(out.getvalue()) if m.get("method") == "textDocument/publishDiagnostics"]
    assert len(published) == 1, published
    return published[0]["params"]["diagnostics"]


def lines_of(diags: list[dict]) -> list[tuple[int, str]]:
    return [(d["range"]["start"]["line"] + 1, d["message"]) for d in diags]


def check(source: str) -> list[tuple[int, int, int, str]]:
    """(line, column, severity, message) of what Python says about a page that Lyn compiles."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        cf = FileCompiler.compile_source(source, file="/app/ui/pages/t.lynpy")
    return [
        (d["range"]["start"]["line"] + 1, d["range"]["start"]["character"] + 1, d["severity"], d["message"])
        for d in host_diagnostics(cf.python_code, source, "/app/ui/pages/t.lynpy")
    ]


class LspHostChecksTest(unittest.TestCase):
    def test_clean_page_gives_nothing(self) -> None:
        self.assertEqual(lsp_diagnostics(PAGE), [])

    def test_undefined_name_in_server_code(self) -> None:
        text = PAGE.replace('return TaskBoardStore.create(clean["title"])', 'return TaskBoardStore.create(nosuchvar["title"])')
        diags = lsp_diagnostics(text)
        self.assertEqual(lines_of(diags), [(6, "name 'nosuchvar' is not defined")])
        d = diags[0]
        self.assertEqual(d["severity"], 1)
        self.assertEqual(d["source"], "python")
        line = text.split("\n")[5]
        self.assertEqual(d["range"]["start"]["character"], line.index("nosuchvar"))
        self.assertEqual(d["range"]["end"]["character"], line.index("nosuchvar") + len("nosuchvar"))

    def test_undefined_name_in_server_markup_is_at_its_line(self) -> None:
        # (markup the browser renders again is checked by Lyn's compiler: it says what the browser can read)
        text = PAGE + '\n\ndef Footer(year: int):\n    return (\n        <footer>\n            <p>{year} {owner_name}</p>\n        </footer>\n    )\n'
        diags = lsp_diagnostics(text)
        self.assertEqual(lines_of(diags), [(30, "name 'owner_name' is not defined")])
        self.assertEqual(diags[0]["range"]["start"]["character"], text.split("\n")[29].index("owner_name"))

    def test_trailing_plus_in_markup(self) -> None:
        text = PAGE.replace("disabled={len(draft.strip()) == 0}", "disabled={len(draft.strip()) == 0 +}")
        self.assertEqual(lines_of(lsp_diagnostics(text)), [(21, "invalid syntax")])

    def test_trailing_plus_in_a_handler_keeps_the_server_up(self) -> None:
        text = PAGE.replace("onSubmit={add}", "onSubmit={add +}")
        self.assertEqual(lines_of(lsp_diagnostics(text)), [(19, "invalid syntax")])

    def test_trailing_plus_in_python_code(self) -> None:
        text = PAGE.replace('        draft = ""', '        draft = "" +')
        diags = lsp_diagnostics(text)
        self.assertEqual(len(diags), 1)
        self.assertEqual(diags[0]["range"]["start"]["line"] + 1, 16)
        self.assertEqual(diags[0]["severity"], 1)

    def test_the_lsp_command(self) -> None:
        """`lynpy lsp` itself, as the editor starts it."""
        text = PAGE.replace('return TaskBoardStore.create(clean["title"])', 'return TaskBoardStore.create(nosuchvar["title"])')
        proc = subprocess.run(
            [sys.executable, os.path.join(ROOT, "bin", "lynpy"), "lsp"],
            input=session(text),
            capture_output=True,
            timeout=60,
            cwd=ROOT,
        )
        published = [m for m in read_frames(proc.stdout) if m.get("method") == "textDocument/publishDiagnostics"]
        self.assertEqual(lines_of(published[0]["params"]["diagnostics"]), [(6, "name 'nosuchvar' is not defined")])

    def test_every_example_and_ui_kit_page_gives_nothing(self) -> None:
        pages = []
        for top in ("examples", os.path.join("lyn", "ui"), "feedback"):
            for dirpath, _dirs, files in os.walk(os.path.join(ROOT, top)):
                pages += [os.path.join(dirpath, f) for f in files if f.endswith(".lynpy")]
        self.assertGreater(len(pages), 40)
        server = LspServer(inp=io.BytesIO(), out=io.BytesIO())
        for page in pages:
            with open(page, encoding="utf-8") as fh:
                text = fh.read()
            with self.subTest(page=os.path.relpath(page, ROOT)):
                self.assertEqual(server.analyze_diagnostics("file://" + page, text), [])

    def test_taskboard_with_a_renamed_local(self) -> None:
        with open(TASKBOARD, encoding="utf-8") as fh:
            text = fh.read()
        lines = text.split("\n")
        self.assertIn('return TaskBoardStore.create(clean["title"], clean["priority"])', lines[12])
        lines[12] = lines[12].replace('clean["title"]', 'nosuchvar["title"]')
        server = LspServer(inp=io.BytesIO(), out=io.BytesIO())
        diags = server.analyze_diagnostics("file://" + TASKBOARD, "\n".join(lines))
        self.assertEqual(lines_of(diags), [(13, "name 'nosuchvar' is not defined")])


class NameCheckTest(unittest.TestCase):
    """Python's scoping rules: what is defined is never reported."""

    def test_scopes_python_defines(self) -> None:
        source = '''import os.path
from bootstrap import Store as S
import json as j

LIMIT = 10


def helper(a, *rest, key=None, **kw):
    global COUNTER
    COUNTER = 1
    total = [x * y for x in rest for y in range(a) if x]
    pairs = {k: v for k, v in kw.items()}
    if any((last := n) > LIMIT for n in rest):
        return last
    try:
        os.path.join("a")
    except ValueError as err:
        return str(err)
    match key:
        case {"id": ident, **others}:
            return ident, others
        case [first, *tail]:
            return first, tail
        case str() as text:
            return text
    with open("f") as fh:
        data = j.load(fh)
    for i, (p, q) in enumerate(pairs.items()):
        del p
    fn = lambda z, w=LIMIT: z + w + COUNTER
    return total, data, S, fn, i, q, later()


def later():
    class Box:
        size = 3
        double = size * 2

        def get(self):
            return __class__, self

    return Box, __name__, __file__


def Index():
    n = state(0)

    def bump():
        n = n + 1

    return <p>{n} {helper(1)}</p>
'''
        self.assertEqual(check(source), [])

    def test_class_names_are_not_seen_in_methods(self) -> None:
        source = '''class Box:
    size = 3

    def get(self):
        return size


def Index():
    return <p>{Box().get()}</p>
'''
        self.assertEqual(check(source), [(5, 16, 1, "name 'size' is not defined")])

    def test_each_use_at_its_own_line(self) -> None:
        source = '''def one():
    return missing


def two():
    return missing + 1


def Index():
    return <p>{one()}{two()}</p>
'''
        self.assertEqual(
            [(line, msg) for line, _c, _s, msg in check(source)],
            [(2, "name 'missing' is not defined"), (6, "name 'missing' is not defined")],
        )

    def test_a_misspelled_decorator(self) -> None:
        source = '''@permision("tasks.view")
def Index():
    return <p>hi</p>
'''
        self.assertEqual(check(source), [(1, 2, 1, "name 'permision' is not defined")])

    def test_lyn_helpers_and_browser_names_in_functions(self) -> None:
        source = '''@permission("tasks.view", label="View")
def Index():
    rows = live("rows", [])
    Page.title("Rows")
    ok = is_allowed("x")

    def warn():
        alert("careful")
        console.log(window.location.href)

    return <p onClick={warn}>{len(rows)} {ok} {z_index("modal")}</p>
'''
        self.assertEqual(check(source), [])

    def test_a_browser_name_at_the_top_of_the_file_is_reported(self) -> None:
        source = '''START = document

def Index():
    return <p>{START}</p>
'''
        self.assertEqual(check(source), [(1, 9, 1, "name 'document' is not defined")])

    def test_star_import_of_another_module_turns_the_name_check_off(self) -> None:
        source = '''from bootstrap import *

def rows():
    return all_rows()

def Index():
    return <p>{len(rows())}</p>
'''
        self.assertEqual(check(source), [])

    def test_name_error_expected_by_the_code(self) -> None:
        source = '''def get():
    try:
        return unicode
    except NameError:
        return str

def Index():
    return <p>{get()}</p>
'''
        self.assertEqual(check(source), [])

    def test_compile_errors_and_warnings(self) -> None:
        source = '''def helper():
    pattern = "\\d+"
    return pattern


def other():
    nonlocal x
    return 1


def Index():
    return <p>{helper()}</p>
'''
        found = check(source)
        self.assertEqual(found[0][0], 7)
        self.assertEqual(found[0][2], 1)
        self.assertIn("nonlocal", found[0][3])
        self.assertEqual(len(found), 1)  # (the first error stops compile())
        warn = check(source.replace("    nonlocal x\n", "    x = 1\n"))
        self.assertEqual([(w[0], w[2]) for w in warn], [(2, 2)])
        self.assertIn("invalid escape sequence", warn[0][3])


class MarkupSyntaxTest(unittest.TestCase):
    """`lynpy check`, `build` and `serve` report a {...} of the markup that isn't Python at its line (before, the
    compiled file failed to load, or the compiler stopped with a SyntaxError of its own)."""

    def test_attribute(self) -> None:
        with self.assertRaises(CompileError) as ctx:
            FileCompiler.compile_source(PAGE.replace("{len(draft.strip()) == 0}", "{len(draft.strip()) == 0 +}"))
        self.assertEqual(ctx.exception.line, 21)
        self.assertEqual(ctx.exception.raw_message, "invalid syntax")

    def test_child_expression(self) -> None:
        with self.assertRaises(CompileError) as ctx:
            FileCompiler.compile_source(PAGE.replace('{t["title"]}', '{t["title"] +}'))
        self.assertEqual(ctx.exception.line, 22)

    def test_handler(self) -> None:
        with self.assertRaises(CompileError) as ctx:
            FileCompiler.compile_source(PAGE.replace("lambda e: (draft := e.target.value)", "lambda e: (draft := e.target.value"))
        self.assertEqual(ctx.exception.line, 20)


if __name__ == "__main__":
    unittest.main()
