"""`lynpy lsp` reports what Python itself says about a page: names nothing defines, and syntax Python rejects
(lyn/lsp/pycheck.py), at the .lynpy line, and nothing for a clean page."""

from __future__ import annotations

import ast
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

    def test_star_imports_of_lyns_own_modules(self) -> None:
        page = "\n\ndef rows():\n    return all_rows()\n\ndef Index():\n    return <p>{len(rows())}</p>\n"
        # (a module of Lyn's with __all__, one without, and one that doesn't import: the check stays on for the first two)
        self.assertEqual([f[3] for f in check("from lyn.errors import *" + page)], ["name 'all_rows' is not defined"])
        self.assertEqual([f[3] for f in check("from lyn.cache import *" + page)], ["name 'all_rows' is not defined"])
        self.assertEqual(check("from lyn.no_such_module import *" + page), [])

    def test_class_bases_annotations_and_dunder_class(self) -> None:
        source = '''class Base:
    pass


class Box(Base, metaclass=type):
    size: int = 3
    other: int = missing_size

    def name(self):
        return __class__.__name__


def Index():
    return <p>{Box().name()}</p>
'''
        self.assertEqual([(f[0], f[3]) for f in check(source)], [(7, "name 'missing_size' is not defined")])
        # (and as Python's compiler sees it, without Lyn: the cell every method has)
        from lyn.lsp.pycheck import NameChecker

        self.assertEqual(NameChecker(ast.parse("class A:\n    def m(self):\n        return __class__\n")).check(), [])
        self.assertEqual(NameChecker(ast.parse("class A:\n    label = __qualname__\n")).check(), [])
        self.assertEqual(NameChecker(ast.parse("class A:\n    def m(self):\n        return __qualname__\n")).check(), [(3, 15, "__qualname__")])

    def test_without_the_browser_compilers_names(self) -> None:
        from unittest import mock

        from lyn.lsp import pycheck

        with mock.patch.dict(sys.modules, {"lyn.compiler.py_to_js": None}):
            self.assertEqual(pycheck._browser_globals(), frozenset())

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


BAD = PAGE.replace('return TaskBoardStore.create(clean["title"])', 'return TaskBoardStore.create(nosuchvar["title"])')


def published(messages: list[dict]) -> list[list[tuple[int, str]]]:
    """The diagnostics of each publishDiagnostics a server writes for a session of these messages, in order."""
    frames = [frame({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})]
    frames += [frame(m) for m in messages]
    frames += [frame({"jsonrpc": "2.0", "id": 2, "method": "shutdown"}), frame({"jsonrpc": "2.0", "method": "exit"})]
    out = io.BytesIO()
    LspServer(inp=io.BytesIO(b"".join(frames)), out=out).run()
    return [
        lines_of(m["params"]["diagnostics"])
        for m in read_frames(out.getvalue())
        if m.get("method") == "textDocument/publishDiagnostics"
    ]


def did_open(text: str, uri: str = "file:///app/ui/pages/index.lynpy") -> dict:
    return {"jsonrpc": "2.0", "method": "textDocument/didOpen", "params": {"textDocument": {"uri": uri, "languageId": "lynpy", "version": 1, "text": text}}}


def did_change(text: str, uri: str = "file:///app/ui/pages/index.lynpy") -> dict:
    return {"jsonrpc": "2.0", "method": "textDocument/didChange", "params": {"textDocument": {"uri": uri, "version": 2}, "contentChanges": [{"text": text}]}}


UNDEFINED = [(6, "name 'nosuchvar' is not defined")]


class EdgeCasesTest(unittest.TestCase):
    """What the editor sees around the check: later edits, closing, line endings, wide characters, big pages, files
    that aren't in a project, and a check that fails."""

    def test_a_newer_change_replaces_the_result(self) -> None:
        self.assertEqual(published([did_open(BAD), did_change(PAGE)]), [UNDEFINED, []])
        self.assertEqual(published([did_open(PAGE), did_change(BAD)]), [[], UNDEFINED])

    def test_closing_the_file_clears_its_diagnostics(self) -> None:
        close = {"jsonrpc": "2.0", "method": "textDocument/didClose", "params": {"textDocument": {"uri": "file:///app/ui/pages/index.lynpy"}}}
        self.assertEqual(published([did_open(BAD), close]), [UNDEFINED, []])

    def test_windows_line_endings(self) -> None:
        diags = lsp_diagnostics(BAD.replace("\n", "\r\n"))
        self.assertEqual(lines_of(diags), UNDEFINED)
        line = BAD.split("\n")[5]
        self.assertEqual(diags[0]["range"]["start"]["character"], line.index("nosuchvar"))
        self.assertEqual(lines_of(lsp_diagnostics(PAGE.replace("\n", "\r\n"))), [])
        crlf = PAGE.replace('        draft = ""', '        draft = "" +').replace("\n", "\r\n")
        self.assertEqual([d["range"]["start"]["line"] for d in lsp_diagnostics(crlf)], [15])

    def test_columns_count_utf16_units(self) -> None:
        # (é is one unit, the emoji two: an editor counts in UTF-16, as LSP says)
        text = BAD.replace('create(nosuchvar["title"])', 'create("é😀", nosuchvar["title"])')
        diags = lsp_diagnostics(text)
        self.assertEqual(lines_of(diags), UNDEFINED)
        line = text.split("\n")[5]
        units = len(line[: line.index("nosuchvar")].encode("utf-16-le")) // 2
        self.assertEqual(units, line.index("nosuchvar") + 1)
        self.assertEqual(diags[0]["range"]["start"]["character"], units)
        self.assertEqual(diags[0]["range"]["end"]["character"], units + len("nosuchvar"))
        # (and a syntax error's range, which runs to the end of the line)
        err = PAGE.replace('        draft = ""', '        draft = "😀" +')
        d = lsp_diagnostics(err)[0]
        self.assertEqual(d["range"]["end"]["character"], len('        draft = "😀" +'.encode("utf-16-le")) // 2)

    def test_a_page_lyn_rejects_gives_lyns_error_alone(self) -> None:
        diags = lsp_diagnostics(BAD.replace("</form>", ""))
        self.assertEqual([d["source"] for d in diags], ["lyn-python"])
        self.assertIn("Unclosed JSX tag <form>", diags[0]["message"])

    def test_a_file_outside_a_project_and_an_unsaved_new_file(self) -> None:
        server = LspServer(inp=io.BytesIO(), out=io.BytesIO())
        for uri in ("file:///tmp/elsewhere/page.lynpy", "untitled:Untitled-1"):
            with self.subTest(uri=uri):
                self.assertEqual(lines_of(server.analyze_diagnostics(uri, BAD)), UNDEFINED)

    def test_a_big_page(self) -> None:
        helpers = "".join(f"\n\ndef helper_{i}(x):\n    y = x + {i}\n    return y\n" for i in range(400))
        text = BAD + helpers + "\n\ndef last():\n    return also_missing\n"
        last = len(text.split("\n")) - 1
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            cf = FileCompiler.compile_source(text, file="/app/ui/pages/big.lynpy")
        found = [(d["range"]["start"]["line"] + 1, d["message"]) for d in host_diagnostics(cf.python_code, text, "/app/ui/pages/big.lynpy")]
        self.assertEqual(found, UNDEFINED + [(last, "name 'also_missing' is not defined")])

    def test_a_failing_compiler_or_check_is_logged_once_and_the_server_goes_on(self) -> None:
        from unittest import mock

        server = LspServer(inp=io.BytesIO(), out=io.BytesIO())
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            with mock.patch("lyn.lsp.server.host_diagnostics", side_effect=RuntimeError("boom")):
                self.assertEqual(server.analyze_diagnostics("file:///a.lynpy", BAD), [])
                self.assertEqual(server.analyze_diagnostics("file:///a.lynpy", BAD), [])
            with mock.patch("lyn.lsp.server.FileCompiler.compile_source", side_effect=KeyError("x")):
                self.assertEqual(server.analyze_diagnostics("file:///a.lynpy", BAD), [])
                self.assertEqual(server.analyze_diagnostics("file:///a.lynpy", BAD), [])
        logged = err.getvalue().strip().split("\n")
        self.assertEqual(len(logged), 2, logged)
        self.assertIn("the Python check failed on /a.lynpy: RuntimeError: boom", logged[0])
        self.assertIn("the compiler failed on /a.lynpy: KeyError", logged[1])
        # (and then it checks again)
        self.assertEqual(lines_of(server.analyze_diagnostics("file:///a.lynpy", BAD)), UNDEFINED)

    def test_what_python_cannot_compile_at_all(self) -> None:
        mark = "# lyn:line=1:1\n"
        self.assertEqual(host_diagnostics(mark + "x = " + "-" * 100000 + "1\n", "x", "/a.lynpy"), [])  # (too deep for compile())
        self.assertEqual(host_diagnostics("x = (\n", "x", "/a.lynpy"), [])  # (in the lines Lyn writes before the page)
        self.assertEqual(host_diagnostics("nosuch\n" + mark + "y = 1\n", "y = 1", "/a.lynpy"), [])

    def test_a_name_lyn_cannot_place_is_at_its_statement(self) -> None:
        code = "# lyn:line=2:2\nvalue = missing_one\n"

        def at(source: str) -> list[tuple[int, int, str]]:
            return [(d["range"]["start"]["line"], d["range"]["start"]["character"], d["message"]) for d in host_diagnostics(code, source, "/a.lynpy")]

        expected = [(1, 4, "name 'missing_one' is not defined")]
        # (a .lynpy text Lyn rejects: the places of its names aren't known)
        self.assertEqual(at("def X():\n    value = missing_one\n    return <div>\n"), expected)
        # (the text doesn't have the name: the line of the statement, at its indent)
        self.assertEqual(at("x = 1\n    value = other_name\n"), expected)

    def test_one_place_for_two_uses(self) -> None:
        # Lyn writes the expression of a {...} twice: one report
        code = "# lyn:line=1:1\na = missing_one\n# lyn:line=1:1\nb = missing_one\n"
        self.assertEqual(lines_of(host_diagnostics(code, "a = missing_one\n", "/a.lynpy")), [(1, "name 'missing_one' is not defined")])

    def test_places_of_code_that_does_not_tokenize_and_lines_past_the_end(self) -> None:
        from lyn.lsp.pycheck import _Places

        places = _Places("x = 1\n", "/a.lynpy")
        places._add('"""never closed', 1, 1)
        places._add("value = name_one", 7, None)
        used: set[tuple[int, int]] = set()
        self.assertEqual(places.take("name_one", 7, None, used), (7, 8))  # (line 7 isn't in the text: the column of the code)
        self.assertEqual(places.take("name_one", 7, None, used), (7, 8))  # (each place once, then again when all are taken)
        self.assertIsNone(places.take("never", 1, None, used))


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

    def test_the_browser_compiler_says_the_same(self) -> None:
        # (the Analyzer stops such code first; the browser's compiler doesn't count on it)
        from lyn.compiler.js_emitter import JsEmitter

        emitter = JsEmitter.__new__(JsEmitter)
        emitter._file = "/a.lynpy"
        with self.assertRaises(CompileError) as ctx:
            emitter._parse("add +", 19)
        self.assertEqual((ctx.exception.line, ctx.exception.raw_message), (19, "invalid syntax"))
        with self.assertRaises(CompileError) as ctx:
            emitter._parse("(a,\n b +)", 7)
        self.assertEqual(ctx.exception.line, 8)
        self.assertEqual(emitter._parse("a + b", 3).lineno, 3)

    def test_handler(self) -> None:
        with self.assertRaises(CompileError) as ctx:
            FileCompiler.compile_source(PAGE.replace("lambda e: (draft := e.target.value)", "lambda e: (draft := e.target.value"))
        self.assertEqual(ctx.exception.line, 20)


if __name__ == "__main__":
    unittest.main()
