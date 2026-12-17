"""Regression tests for feedback/doc-challenge-2026-12-17.md, compiler side: the Python-to-JS compiler never emits
code it can't translate (a compile error with file:line instead), and the JS it emits runs as the Python would.

Compiled handlers and helpers run in Node with the real browser runtime (runtime/dist/lyn.js and the py.json
helpers a page gets), so these tests check what the browser does, not the text of the JS.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
import warnings
from contextlib import redirect_stderr, redirect_stdout
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lyn import CompileError, FileCompiler
from lyn.cli import Cli
from lyn.config import Config
from lyn.project import Project
from lyn.runtime.browser_runtime import DIST_DIR, BrowserRuntime

NODE = shutil.which("node")


def compile_src(src: str, name: str = "t.lynpy") -> Any:
    return FileCompiler.compile_source(textwrap.dedent(src), file=name)


def node_check(js: str | dict[str, str]) -> None:
    """Fails unless the browser could parse the JS (one file, or {name: js} checked in one Node run)."""
    files = js if isinstance(js, dict) else {"compiled": js}
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as fh:
        json.dump(files, fh)
        path = fh.name
    script = (
        "const vm = require('vm'); const files = JSON.parse(require('fs').readFileSync(process.argv[1], 'utf8'));"
        "let bad = 0; for (const [name, js] of Object.entries(files)) { try { new vm.Script(js, { filename: name }); }"
        " catch (e) { bad++; console.error(name + ': ' + e.message + '\\n' + js); } } process.exit(bad ? 1 : 0);"
    )
    try:
        res = subprocess.run([NODE, "-e", script, path], capture_output=True, text=True)
    finally:
        os.unlink(path)
    if res.returncode != 0:
        raise AssertionError("the compiled JS doesn't parse:\n" + res.stderr[-4000:])


def run_js(cf: Any, script: str) -> Any:
    """Runs the compiled file in Node with the browser runtime (so JS that doesn't parse fails), then `script`,
    which sets `out`; returns out.
    Islands register into `defs` (name -> definition), so `defs.C.events[0].fn(s, p, e)` runs a handler; server
    calls are recorded in `calls`."""
    code = (
        "global.window = global;\n"
        "global.document = { readyState: 'complete', querySelectorAll: () => [], querySelector: () => null, "
        "addEventListener() {} };\n"
        f"require({json.dumps(os.path.join(DIST_DIR, 'lyn.js'))});\n"
        "const defs = {}; const calls = [];\n"
        "__lyn.register = (n, d) => { defs[n] = d; };\n"
        "__lyn.callServer = async (name, args) => { calls.push([name, args]); return 'from ' + name; };\n"
        + BrowserRuntime.py_bundle_for(cf.used_py) + "\n"
        + cf.js_code + "\n"
        + "let out;\n(async () => {\n" + script + "\n})().then(() => console.log(JSON.stringify(out)), "
        "(e) => { console.log(JSON.stringify({ uncaught: String(e && e.name) + ': ' + String(e && e.message) })); });\n"
    )
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as fh:
        fh.write(code)
        path = fh.name
    try:
        res = subprocess.run([NODE, path], capture_output=True, text=True, timeout=30)
    finally:
        os.unlink(path)
    if res.returncode != 0:
        raise AssertionError("Node failed:\n" + res.stderr[-3000:])
    return json.loads(res.stdout.strip().splitlines()[-1])


def handler_result(src: str, comp: str, idx: int, state: dict[str, Any]) -> dict[str, Any]:
    """The state after the comp's idx-th event handler ran on `state`."""
    cf = compile_src(src)
    return run_js(cf, f"const s = {json.dumps(state)}; await defs.{comp}.events[{idx}].fn(s, {{}}, {{}}); out = s;")


@unittest.skipIf(NODE is None, "node not installed")
class BrowserCodeRunsAsPythonTest(unittest.TestCase):
    def test_dc01_js_reserved_and_runtime_names_are_renamed(self) -> None:
        # A local named new, default or this was `let new = ...`: a SyntaxError that killed every island on the page
        src = """
        def Kw():
            n = state(0)
            log = state([])
            def go():
                new = n + 1
                default = 2
                this = 3
                s = 4
                p = 5
                e = 6
                document = 7
                __r = 8
                n = new + default + this + s + p + e + document + __r
            def loops():
                out = []
                for this in [1, 2]:
                    out.append(this)
                for s, p in [(3, 4)]:
                    out.append(s + p)
                out.extend([new * 2 for new in [5]])
                log = out
            return <div><button onClick={go}>go</button><button onClick={loops}>l</button><p>{n}</p></div>
        """
        self.assertEqual(handler_result(src, "Kw", 0, {"n": 1, "log": []})["n"], 37)
        self.assertEqual(handler_result(src, "Kw", 1, {"n": 0, "log": []})["log"], [1, 2, 7, 10])

    def test_dc01_reserved_names_in_params_lambdas_helpers_and_except(self) -> None:
        src = """
        def calc(new, default=3, *this):
            try:
                return new + default + len(this)
            except Exception as delete:
                return str(delete)

        def C():
            r = state(None)
            def go(var):
                f = lambda let, yield_=2: let * yield_
                r = f(5)
            return <div><button onClick={go}>go</button><p>{[calc(1), calc(1, 2, 9, 9), r]}</p></div>
        """
        cf = compile_src(src)
        out = run_js(cf, "const s = { r: null }; await defs.C.events[0].fn(s, {}, {}); out = defs.C.texts['0'](s, {});")
        self.assertEqual(out, [4, 5, 10])

    def test_dc04_tuple_assignment_to_items_and_unpacking(self) -> None:
        src = """
        def Board():
            xs = state([10, 11, 12])
            info = state(None)
            def swap():
                cards = list(xs)
                i = 1
                j = 0
                cards[i], cards[j] = cards[j], cards[i]
                xs = cards
            def unpack():
                a, (b, c) = 1, [2, 3]
                first, *rest = [4, 5, 6]
                *init, last = "xyz"
                x = y = []
                x.append(1)
                try:
                    p, q = [1, 2, 3]
                    err = None
                except ValueError as ex:
                    err = str(ex)
                info = [a, b, c, first, rest, init, last, y, err]
            return <div><button onClick={swap}>s</button><button onClick={unpack}>u</button><p>{len(xs)}</p></div>
        """
        self.assertEqual(handler_result(src, "Board", 0, {"xs": [10, 11, 12], "info": None})["xs"], [11, 10, 12])
        self.assertEqual(
            handler_result(src, "Board", 1, {"xs": [], "info": None})["info"],
            [1, 2, 3, 4, [5, 6], ["x", "y"], "z", [1], "too many values to unpack (expected 2)"],
        )

    def test_dc05_several_except_clauses_else_finally_and_reraise(self) -> None:
        src = """
        def Ex():
            r = state([])
            def go():
                out = []
                try:
                    sorted([1, "a"])
                except ValueError:
                    out.append("ValueError")
                except TypeError as ex:
                    out.append(type(ex).__name__)
                except Exception:
                    out.append("Exception")
                try:
                    {}["zz"]
                except (IndexError, ValueError):
                    out.append("wrong")
                except LookupError as ex:
                    out.append("LookupError " + str(ex))
                try:
                    v = int("12")
                except ValueError:
                    v = -1
                else:
                    out.append("else " + str(v))
                finally:
                    out.append("finally")
                try:
                    try:
                        1 / 0
                    except ZeroDivisionError:
                        out.append("inner")
                        raise
                except ArithmeticError as ex:
                    out.append("outer " + type(ex).__name__)
                try:
                    raise ValueError("bad", 2)
                except Exception as ex:
                    out.append(str(ex))
                try:
                    assert len(out) == 0, "not empty"
                except AssertionError as ex:
                    out.append("assert " + str(ex))
                r = out
            return <div><button onClick={go}>go</button><p>{len(r)}</p></div>
        """
        self.assertEqual(
            handler_result(src, "Ex", 0, {"r": []})["r"],
            ["TypeError", "LookupError 'zz'", "else 12", "finally", "inner", "outer ZeroDivisionError",
             "('bad', 2)", "assert not empty"],
        )

    def test_dc05_an_error_no_clause_catches_goes_on_up(self) -> None:
        src = """
        def Ex():
            r = state(None)
            def go():
                try:
                    [][3]
                except KeyError:
                    r = "caught the wrong one"
            return <div><button onClick={go}>go</button><p>{r}</p></div>
        """
        cf = compile_src(src)
        out = run_js(cf, "const s = { r: null }; try { await defs.Ex.events[0].fn(s, {}, {}); out = 'no error'; } "
                         "catch (e) { out = [e.name, s.r]; }")
        self.assertEqual(out, ["IndexError", None])

    def test_python_scoping_a_local_set_in_a_block_is_there_after_it(self) -> None:
        # Each `let` used to be inside its block: `if c: y = 1 else: y = 2; return y` was a ReferenceError
        src = """
        def pick(c, xs):
            if c:
                y = "yes"
            else:
                y = "no"
            for item in xs:
                pass
            try:
                z = int("x")
            except ValueError:
                z = 0
            while c:
                w = 1
                break
            return [y, item, z, w if c else None]

        def S():
            t = state(0)
            return <p>{pick(t, [1, 2, 3])}</p>
        """
        cf = compile_src(src)
        self.assertEqual(run_js(cf, "out = [__pe.fn.pick(true, [1, 2, 3]), __pe.fn.pick(false, ['a'])];"),
                         [["yes", 3, 0, 1], ["no", "a", 0, None]])

    def test_keyword_arguments_reach_their_parameters(self) -> None:
        src = """
        def K():
            t = state(0)
            def label(text, width=6, fill="."):
                return text.ljust(width, fill)
            def go():
                xs = [3, 1, 2]
                xs.sort(reverse=True)
                ys = ["bb", "a", "ccc"]
                ys.sort(key=len)
                def inner(a, b=10):
                    return a + b
                t = [label("ab"), label("ab", fill="-"), label(width=3, text="x"), round(2.567, ndigits=2),
                     list(enumerate("ab", start=1)), int("ff", base=16), sum([1, 2], start=10),
                     min([3, 1, 2], key=lambda v: -v), max([], default=0), "a,b,c".split(",", maxsplit=1),
                     "{} {name}".format(1, name="x"), xs, ys, inner(1, b=2), dict(a=1, b=2), print("from a handler")]
            return <div><button onClick={go}>go</button><p>{len(str(t))}</p></div>
        """
        self.assertEqual(
            handler_result(src, "K", 0, {"t": 0})["t"],
            ["ab....", "ab----", "x..", 2.57, [[1, "a"], [2, "b"]], 255, 13, 3, 0, ["a", "b,c"], "1 x", [3, 2, 1],
             ["a", "bb", "ccc"], 3, {"a": 1, "b": 2}, None],
        )

    def test_builtins_isinstance_chr_ord_hex_and_fstring_conversions(self) -> None:
        src = """
        def B():
            t = state(0)
            def go():
                t = [isinstance(1, int), isinstance("a", (int, str)), isinstance(None, type(None)),
                     isinstance([], dict), isinstance(True, int), isinstance(1.5, float), chr(65), ord("é"),
                     hex(255), bin(5), oct(8), f"{'x'!r}|{'y'!s}|{'é'!a}|{3!r:>4}", type({}).__name__,
                     (1).__class__.__name__ if False else "ok"]
            return <div><button onClick={go}>go</button><p>{t}</p></div>
        """
        self.assertEqual(
            handler_result(src, "B", 0, {"t": 0})["t"],
            [True, True, True, False, True, True, "A", 233, "0xff", "0b101", "0o10", "'x'|y|'\\xe9'|   3", "dict", "ok"],
        )

    def test_python_errors_for_division_and_ordering(self) -> None:
        src = """
        def D():
            r = state(None)
            def go():
                out = []
                for a, b in [(1, 0), (1.5, 0.0)]:
                    try:
                        a / b
                    except ZeroDivisionError as ex:
                        out.append(str(ex))
                try:
                    x = 5
                    x /= 0
                except ZeroDivisionError:
                    out.append("x /= 0")
                try:
                    None < 1
                except TypeError:
                    out.append("None < 1")
                out.append([10] < [9])
                out.append("😀" < "\\uffff")
                r = out
            return <div><button onClick={go}>go</button><p>{r}</p></div>
        """
        self.assertEqual(
            handler_result(src, "D", 0, {"r": None})["r"],
            ["division by zero", "division by zero", "x /= 0", "None < 1", False, False],
        )

    def test_dc25_a_def_inside_the_component_runs_in_the_browser(self) -> None:
        # docs/components.md, "Sharing code between handlers": a module-level function a handler calls is an RPC;
        # one written inside the component runs in the browser
        src = """
        def save_title(title: str) -> str:      # module level, called by a handler: an RPC
            if not title.strip():
                raise RpcError("Title is required", 400)   # validate on the server too
            return title.strip()

        def Board():
            title = state("")
            error = state("")

            def validate_title(t):              # inside the component: runs in the browser
                t = t.strip()
                if not t:
                    return "Title is required"
                if len(t) > 80:
                    return "Too long"
                return ""

            def add():
                error = validate_title(title)
                if not error:
                    save_title(title)

            return <div><input value={title} onInput={lambda e: (title := e.target.value)} />
                <button onClick={add}>Add</button><p>{error}</p></div>
        """
        cf = compile_src(src)
        out = run_js(cf, "const add = defs.Board.events.find((ev) => ev.event === 'click').fn;"
                         "const a = { title: '  ', error: '' }; await add(a, {}, {});"
                         "const b = { title: 'x'.repeat(81), error: '' }; await add(b, {}, {});"
                         "const c = { title: ' ok ', error: '' }; await add(c, {}, {});"
                         "out = [a.error, b.error, c.error, calls];")
        self.assertEqual(out, ["Title is required", "Too long", "", [["save_title", [" ok "]]]])

    def test_module_constants_and_helpers_the_browser_uses(self) -> None:
        src = """
        STATUSES = ["todo", "doing", "done"]
        PAGE = 2

        def label(s):
            return s.title()

        LABELS = [label(s) for s in STATUSES]

        def C():
            page = state(0)
            return <p>{LABELS[page % len(LABELS)] + ":" + str(page * PAGE)}</p>
        """
        cf = compile_src(src)
        self.assertLess(cf.js_code.index("__pe.fn.label ="), cf.js_code.index("__pe.fn.LABELS ="))
        out = run_js(cf, "out = defs.C.texts['0']({ page: 4 }, {});")
        self.assertEqual(out, "Doing:8")

    def test_handler_comprehension_that_calls_the_server_waits_for_it(self) -> None:
        src = """
        def save(x):
            return x

        def C():
            r = state([])
            def go():
                r = [save(x) for x in [1, 2] if save(x)]
            return <div><button onClick={go}>go</button><p>{len(r)}</p></div>
        """
        out = handler_result(src, "C", 0, {"r": []})
        self.assertEqual(out["r"], ["from save", "from save"])

    def test_a_refused_server_call_is_an_rpc_error_in_the_handler(self) -> None:
        src = """
        def load(n):
            return n

        def C():
            r = state(None)
            def go():
                out = []
                try:
                    load(1)
                except KeyError:
                    out.append("wrong")
                except RpcError as ex:
                    out.append([str(ex), ex.status, type(ex).__name__, isinstance(ex, RpcError)])
                try:
                    load(2)
                except Exception as ex:
                    out.append("Exception catches it too")
                r = out
            return <div><button onClick={go}>go</button><p>{r}</p></div>
        """
        cf = compile_src(src)
        out = run_js(cf, "__lyn.callServer = async (name) => { const err = new Error('Not found'); "
                         "err.name = 'LynServerError'; err.status = 404; throw err; };"
                         "const s = { r: null }; await defs.C.events[0].fn(s, {}, {}); out = s.r;")
        self.assertEqual(out, [["Not found", 404, "RpcError", True], "Exception catches it too"])

    def test_onclick_a_server_function_calls_it(self) -> None:
        src = """
        def refresh():
            return 1

        def C():
            n = state(0)
            return <div><button onClick={refresh}>r</button><p>{n}</p></div>
        """
        cf = compile_src(src)
        self.assertTrue(next(f for f in cf.functions if f.name == "refresh").called_from_handlers)
        self.assertEqual(run_js(cf, "await defs.C.events[0].fn({}, {}, {}); out = calls;"), [["refresh", []]])


class CompileErrorsInsteadOfBrokenJsTest(unittest.TestCase):
    def assertCompileError(self, src: str, line: int, *needles: str) -> CompileError:
        with self.assertRaises(CompileError) as ctx:
            compile_src(src, "bad.lynpy")
        err = ctx.exception
        self.assertEqual((err.file, err.line), ("bad.lynpy", line), str(err))
        for needle in needles:
            self.assertIn(needle, err.raw_message)
        return err

    def test_dc06_helper_that_calls_an_rpc_used_in_markup(self) -> None:
        # run_all calls run_case, which a handler calls (so it is an RPC): markup can't wait for it
        self.assertCompileError(
            """
            def run_case(x):
                return x

            def run_all(xs):
                return [run_case(x) for x in xs]

            def P():
                xs = state([1])
                def ask():
                    run_case(1)
                return <div><button onClick={ask}>a</button><p>{run_all(xs)}</p></div>
            """,
            12,
            "run_all()",
            "run_case() runs on the server",
        )

    def test_dc06_function_from_another_file_called_by_a_handler(self) -> None:
        self.assertCompileError(
            """
            def Secure():
                out = state("")
                def load():
                    out = str(admin_stats())
                return <div><button onClick={load}>a</button><p>{out}</p></div>
            """,
            5,
            "admin_stats() isn't a function of this file",
        )

    def test_dc06_helper_the_browser_cant_run_reports_why(self) -> None:
        self.assertCompileError(
            """
            import os

            def where(x):
                return os.getcwd() + x

            def P():
                n = state("")
                return <p>{where(n)}</p>
            """,
            9,
            "where()",
            "os is imported by this file",
        )

    def test_component_local_computed_on_the_server_only(self) -> None:
        self.assertCompileError(
            """
            def load_rows():
                return Db.table("rows").all()

            def P():
                rows = load_rows()
                n = state(0)
                return <p>{len(rows) + n}</p>
            """,
            6,
            "load_rows()",
        )
        self.assertCompileError(
            """
            def P(start: int = 0):
                total = start
                total = total + 1
                n = state(0)
                return <p>{total + n}</p>
            """,
            6,
            "total is computed when the server renders <P>",
        )

    def test_constructs_the_browser_does_not_have(self) -> None:
        cases = [
            ("for x in xs:\n            pass\n        else:\n            pass", "for ... else"),
            ("with open('f') as fh:\n            pass", "`with`"),
            ("seen = set()\n        seen.add(1)", ".add()"),
            ("x = xs @ xs", "MatMult"),
            ("x = b'raw'", "bytes literals"),
            ("raise RpcError('no', 400)", "builtin exceptions"),
            ("try:\n            pass\n        except OSError:\n            pass", "OSError isn't one"),
            ("x = yield 1", "yield"),
            ("x = 'a'.encode()", ".encode()"),
            ("x = sorted(xs, cmp=1)", "no parameter cmp"),
            ("x = len(xs, key=1)", "keyword arguments to len()"),
            ("global xs", "`global`"),
        ]
        for body, needle in cases:
            src = f"""
def C():
    xs = state([])
    def go():
        {body}
    return <div><button onClick={{go}}>g</button><p>{{len(xs)}}</p></div>
"""
            with self.subTest(body=body), self.assertRaises(CompileError) as ctx:
                FileCompiler.compile_source(src, file="bad.lynpy")
            self.assertEqual(ctx.exception.file, "bad.lynpy")
            self.assertGreaterEqual(ctx.exception.line, 5, str(ctx.exception))
            self.assertIn(needle, ctx.exception.raw_message)

    @unittest.skipIf(NODE is None, "node not installed")
    def test_every_compiled_file_in_the_repository_parses_as_js(self) -> None:
        repo = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        compiled: dict[str, str] = {}
        for root, dirs, files in os.walk(repo):
            dirs[:] = [d for d in dirs if d not in ("node_modules", ".git", ".lyn-cache")]
            for name in files:
                if name.endswith(".lynpy"):
                    path = os.path.join(root, name)
                    cf = FileCompiler.compile_file(path)
                    if cf.js_code.strip():
                        compiled[os.path.relpath(path, repo)] = cf.js_code
        self.assertGreater(len(compiled), 10)
        node_check(compiled)

    def test_check_reports_browser_compile_errors_with_file_and_line(self) -> None:
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, True)
        os.makedirs(os.path.join(root, "ui", "pages"))
        with open(os.path.join(root, "ui", "pages", "index.lynpy"), "w", encoding="utf-8") as fh:
            fh.write("def Index():\n    out = state('')\n    def load():\n        out = other_file_fn()\n"
                     "    return <div><button onClick={load}>a</button>{out}</div>\n")
        buf = io.StringIO()
        with redirect_stdout(buf), redirect_stderr(io.StringIO()):
            code = Cli.run(["check", root, "--format=json"])
        self.assertEqual(code, 1)
        report = json.loads(buf.getvalue())
        self.assertFalse(report["ok"])
        self.assertEqual(report["errors"][0]["line"], 4)
        self.assertIn("other_file_fn()", report["errors"][0]["message"])


class PythonSideFixesTest(unittest.TestCase):
    def _project(self, files: dict[str, str]) -> str:
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, True)
        for rel, src in files.items():
            path = os.path.join(root, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(textwrap.dedent(src))
        return root

    def test_dc14_module_code_runs_in_the_files_order(self) -> None:
        root = self._project({
            "ui/pages/index.lynpy": """
            def make() -> list:
                return [1, 2, 3]

            DATA = make()

            def Index():
                return <p>{len(DATA)}</p>
            """,
        })
        project = Project(Config.load_file(root))
        self.assertIn("<p>3</p>", str(project.render_component("Index")))

    def test_dc14_an_error_while_a_file_loads_is_a_compile_error_at_its_line(self) -> None:
        root = self._project({
            "ui/pages/index.lynpy": """
            def Index():
                return <p>{len(DATA)}</p>

            # a comment
            DATA = make_rows()
            """,
        })
        with self.assertRaises(CompileError) as ctx:
            Project(Config.load_file(root))
        self.assertEqual(ctx.exception.line, 6)
        self.assertTrue(ctx.exception.file.endswith("index.lynpy"))
        self.assertIn("NameError: name 'make_rows' is not defined", ctx.exception.raw_message)

    def test_dc14_serve_reports_a_file_that_fails_to_load_without_a_traceback(self) -> None:
        root = self._project({"ui/pages/index.lynpy": "def Index():\n    return <p>{DATA}</p>\n\nDATA = make_rows()\n"})
        err = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(err):
            code = Cli.run(["serve", root, "--port", "9239", "--no-hot"])
        self.assertEqual(code, 1)
        self.assertIn("index.lynpy:4:1: NameError: name 'make_rows' is not defined", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())

    def test_dc14_tracebacks_point_at_the_lynpy_line(self) -> None:
        root = self._project({
            "ui/pages/index.lynpy": """
            def helper(x):
                y = x + 1

                return y / 0

            def Index():
                return <p>{helper(1)}</p>
            """,
        })
        project = Project(Config.load_file(root))
        try:
            project.render_component("Index")
        except ZeroDivisionError as exc:
            frames = []
            tb = exc.__traceback__
            while tb is not None:
                if tb.tb_frame.f_code.co_filename.endswith("index.lynpy"):
                    frames.append((tb.tb_frame.f_code.co_name, tb.tb_lineno))
                tb = tb.tb_next
            self.assertEqual(frames, [("Index", 8), ("helper", 5)])
        else:
            self.fail("no ZeroDivisionError")

    def test_dc12_textarea_value_is_its_content(self) -> None:
        cf = compile_src("""
        def T():
            text = state("a,\\"b\\" <c>\\nline 2")
            other = state("")
            return <div><textarea value={text} onInput={lambda e: (text := e.target.value)}></textarea><textarea value="static"></textarea><textarea value={None}></textarea></div>
        """)
        ns: dict[str, Any] = {}
        exec(compile(cf.python_code, "t.lynpy", "exec"), ns)  # noqa: S102 - compiled test source
        from lyn.runtime.component_context import ComponentContext

        ComponentContext.reset()
        html = str(ns["T"]())
        self.assertIn('<textarea data-pe-e="0">\na,&quot;b&quot; &lt;c&gt;\nline 2</textarea>', html)
        self.assertIn("<textarea>\nstatic</textarea><textarea>\n</textarea>", html)
        self.assertNotIn("value=", html)
        self.assertIn('attr: "value"', cf.js_code)  # the browser still keeps it in step with the state

    def test_dc24_no_syntax_warning_for_markup_the_user_did_not_write(self) -> None:
        cf = compile_src("""
        def Boom():
            return <div html={"<b>trusted</b>"} />
        """)
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            code = compile(cf.python_code, "boom.lynpy", "exec")
        ns: dict[str, Any] = {}
        exec(code, ns)  # noqa: S102 - compiled test source
        self.assertEqual(str(ns["Boom"]()), '<div data-pe-html=""><b>trusted</b></div>')


if __name__ == "__main__":
    unittest.main()
