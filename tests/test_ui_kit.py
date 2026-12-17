"""Built-in UI components (DataTable, Pagination, VirtualList, CrudPanel), the UI kit and `lynpy ui:*`."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest

from lyn import AppTester
from lyn.cli import Cli
from lyn.compiler.file_compiler import FileCompiler
from lyn.runtime.browser_runtime import BrowserRuntime
from lyn.ui import UiError, UiKit

BUILT_INS = ["DataTable", "Pagination", "VirtualList", "CrudPanel"]
NODE = shutil.which("node")


def _cli(*args: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = Cli(list(args)).execute()
    return code, out.getvalue(), err.getvalue()


def _read(path: str) -> str:
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def _new_app(root: str) -> str:
    app = os.path.join(root, "app")
    _cli("new", app)
    return app


def _run_island_js(source: str, file: str, body: str) -> dict:
    """Runs a component's emitted JS in Node with a stub runtime, then `body` (which sets `out`)."""
    cf = FileCompiler.compile_source(source, file=file)
    py_bundle = BrowserRuntime.py_bundle_for(list(set(cf.used_py) | {"bool", "eq"}))
    script = f"""
const window = globalThis;
const __pe = {{ fn: {{}}, h: (tag, attrs, ...kids) => ({{ tag, attrs, kids }}), frag: (...k) => k }};
let registered = null;
const __lyn = {{ register: (name, def) => {{ registered = {{ name, def }}; }}, guard: (name, fn) => fn() }};
{py_bundle}
{cf.js_code}
const out = {{}};
{body}
console.log(JSON.stringify(out));
"""
    res = subprocess.run([NODE, "-e", script], capture_output=True, text=True, check=True)
    return json.loads(res.stdout)


class UiKitCatalogTest(unittest.TestCase):
    def test_catalog_matches_lyn_php_built_ins(self) -> None:
        catalog = UiKit.catalog()
        self.assertEqual(sorted(catalog), sorted(BUILT_INS))
        self.assertEqual(catalog["DataTable"]["category"], "Data")
        self.assertEqual(catalog["Pagination"]["category"], "Navigation")
        self.assertEqual(catalog["CrudPanel"]["category"], "CRUD")
        for entry in catalog.values():
            self.assertTrue(os.path.isfile(entry["file"]), entry["file"])

    def test_every_built_in_compiles_and_only_pagination_is_static(self) -> None:
        for name in BUILT_INS:
            cf = FileCompiler.compile_source(UiKit.source(name), file=f"{name}.lynpy")
            comps = {c.name: c for c in cf.components}
            self.assertIn(name, comps)
            self.assertEqual(comps[name].is_interactive, name != "Pagination", name)
            # No built-in calls back to the server: everything runs in the island.
            self.assertFalse(any(fn.called_from_handlers for fn in cf.functions), name)
            for fn in cf.functions:
                self.assertTrue(fn.can_run_in_browser, f"{name}: {fn.name}() must compile to JS")
        self.assertEqual(FileCompiler.compile_source(UiKit.source("Pagination"), file="P.lynpy").js_code.strip(), "")

    def test_find_is_case_insensitive_and_unknown_names_fail(self) -> None:
        self.assertEqual(UiKit.find("datatable")["name"], "DataTable")
        with self.assertRaises(UiError):
            UiKit.find("Nope")


class UiKitFilesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_add_writes_into_components_and_refuses_to_overwrite(self) -> None:
        app = _new_app(self.tmp)
        dest = UiKit.components_dir(app)
        self.assertEqual(dest, os.path.join(app, "ui", "components"))
        path = UiKit.add("crudpanel", dest)
        self.assertTrue(path.endswith(os.path.join("ui", "components", "CrudPanel.lynpy")))
        with self.assertRaises(UiError):
            UiKit.add("CrudPanel", dest)
        self.assertEqual(UiKit.add("CrudPanel", dest, overwrite=True), path)

    def test_components_dir_never_lands_in_pages(self) -> None:
        app = os.path.join(self.tmp, "pagesonly")
        os.makedirs(app)
        with open(os.path.join(app, "lyn.json"), "w", encoding="utf-8") as fh:
            json.dump({"sources": ["ui/pages"], "pages": "ui/pages"}, fh)
        with self.assertRaises(UiError):
            UiKit.components_dir(app)

    def test_export_then_install_round_trip(self) -> None:
        app = _new_app(self.tmp)
        src = os.path.join(self.tmp, "Badge.lynpy")
        with open(src, "w", encoding="utf-8") as fh:
            fh.write('def Badge(label: str):\n    return <span class="badge">{label}</span>\n')
        out = os.path.join(self.tmp, "dist", "Badge.lyn-ui.json")
        bundle = UiKit.export(src, out, {"version": "2.1.0", "author": "Ada", "tags": ["badge"]})
        self.assertEqual(bundle["schema"], "lyn-ui/v1")
        self.assertEqual(bundle["language"], "python")
        self.assertEqual(bundle["components"], ["Badge"])
        self.assertEqual(json.loads(_read(out))["version"], "2.1.0")

        path = UiKit.install(out, UiKit.components_dir(app))
        self.assertEqual(_read(path), _read(src))
        # The JSON itself works too.
        self.assertTrue(UiKit.install(json.dumps(bundle), UiKit.components_dir(app), overwrite=True))

    def test_install_refuses_bad_or_foreign_bundles(self) -> None:
        dest = os.path.join(self.tmp, "c")
        good = {"schema": "lyn-ui/v1", "name": "X", "source": "def X():\n    return <b>x</b>\n"}
        cases = {
            "not json": "{",
            "wrong schema": json.dumps({**good, "schema": "other/v9"}),
            "no source": json.dumps({**good, "source": ""}),
            "php bundle": json.dumps({**good, "source": "<?php\nfunction X(): mixed { return <b>x</b>; }\n"}),
            "java bundle": json.dumps({**good, "language": "java"}),
            "bad name": json.dumps({**good, "name": "../../evil"}),
            "no component": json.dumps({**good, "source": "def helper():\n    return 1\n"}),
            "does not compile": json.dumps({**good, "source": "def X():\n    return <div><span></div>\n"}),
        }
        for label, raw in cases.items():
            with self.subTest(label), self.assertRaises(UiError):
                UiKit.install(raw, dest)
        self.assertFalse(os.path.exists(dest), "nothing is written when a bundle is refused")
        with self.assertRaises(UiError):
            UiKit.install(json.dumps({**good, "source": "#" * (3 * 1024 * 1024)}), dest)

    def test_cli_commands(self) -> None:
        app = _new_app(self.tmp)
        code, out, _ = _cli("ui:list")
        self.assertEqual(code, 0)
        for name in BUILT_INS:
            self.assertIn(name, out)
        code, out, _ = _cli("ui:list", "--json")
        self.assertEqual(sorted(i["name"] for i in json.loads(out)), sorted(BUILT_INS))

        for name in BUILT_INS:
            code, out, err = _cli("ui:add", name, app)
            self.assertEqual(code, 0, err)
        code, _out, err = _cli("ui:add", "DataTable", app)
        self.assertEqual(code, 1)
        self.assertIn("already exists", err)
        self.assertEqual(_cli("ui:add", "DataTable", app, "--force")[0], 0)
        self.assertEqual(_cli("ui:add", "Nope", app)[0], 1)

        comp = os.path.join(app, "ui", "components", "Pagination.lynpy")
        bundle = os.path.join(self.tmp, "P.lyn-ui.json")
        code, out, err = _cli("ui:export", comp, f"--out={bundle}", "--name=Pager", "--tags=nav,pages")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(_read(bundle))["tags"], ["nav", "pages"])
        code, out, err = _cli("ui:install", bundle, app)
        self.assertEqual(code, 0, err)
        self.assertTrue(os.path.isfile(os.path.join(app, "ui", "components", "Pager.lynpy")))
        self.assertEqual(_cli("ui:install")[0], 1)


class BuiltInComponentsRenderTest(unittest.TestCase):
    """The installed components render in an app (server side; the browser side is below)."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.mkdtemp()
        app = _new_app(cls.tmp)
        for name in BUILT_INS:
            UiKit.add(name, UiKit.components_dir(app))
        pages = os.path.join(app, "ui", "pages")
        files = {
            "people.lynpy": (
                "def rows():\n"
                "    return [{'id': i, 'name': f'Person {i}', 'age': 90 - i} for i in range(1, 31)]\n\n\n"
                "def People():\n"
                "    return <DataTable rows={rows()} columns={[{'key': 'name', 'label': 'Name'}, {'key': 'age', 'label': 'Age'}]} per_page={10} title=\"People\" />\n"
            ),
            "log.lynpy": (
                "def Log():\n"
                "    return <VirtualList rows={[{'id': i, 'msg': f'line {i}'} for i in range(5000)]} columns={[{'key': 'msg', 'label': 'Message'}]} />\n"
            ),
            "admin.lynpy": (
                "def Admin():\n"
                "    return <CrudPanel title=\"Products\" columns={[{'key': 'name', 'label': 'Name', 'required': True}]} initial_rows={[{'id': 7, 'name': 'Mug'}]} />\n"
            ),
            "numbers.lynpy": (
                "def Numbers(page: int):\n"
                "    return <Pagination page={page} last_page={12} total={240} base_url=\"/numbers/\" />\n"
            ),
        }
        for fn, src in files.items():
            with open(os.path.join(pages, fn), "w", encoding="utf-8") as fh:
                fh.write(src)
        cls.tester = AppTester.from_config(app)

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_data_table(self) -> None:
        res = self.tester.get("/people").assert_ok()
        res.assert_see('data-pe-comp="DataTable"').assert_see("People").assert_see("Person 1<")
        # Sorted by the first column, as text: Person 1, Person 10 ... Person 18 fill page 1.
        res.assert_see("Person 18<").assert_dont_see("Person 19<").assert_dont_see("Person 2<")
        res.assert_see("Age").assert_see("Name ▲")
        res.assert_see("<!--pe:t:")

    def test_virtual_list_renders_only_a_window(self) -> None:
        res = self.tester.get("/log").assert_ok()
        res.assert_see("Window 1–19 of 5,000").assert_see("line 18<").assert_dont_see("line 19<")
        res.assert_see("height:200000px")

    def test_crud_panel(self) -> None:
        res = self.tester.get("/admin").assert_ok()
        res.assert_see('data-pe-comp="CrudPanel"').assert_see("Mug").assert_see("+ New").assert_see("--> total</span>")

    def test_pagination_is_static_html(self) -> None:
        res = self.tester.get("/numbers/6").assert_ok()
        res.assert_see('href="/numbers/5" rel="prev"').assert_see('href="/numbers/7" rel="next"')
        res.assert_see('aria-current="page"').assert_see("<strong>101</strong>")
        res.assert_see('href="/numbers/12"').assert_dont_see('href="/numbers/9"')
        res.assert_dont_see("data-pe-id")
        first = self.tester.get("/numbers/1").assert_ok()
        first.assert_see('aria-disabled="true"').assert_dont_see('rel="prev"')


@unittest.skipIf(NODE is None, "node not installed")
class BuiltInComponentsBrowserTest(unittest.TestCase):
    """The same helpers and bindings, run as the JavaScript the browser gets."""

    def test_data_table_helpers_match_python(self) -> None:
        rows = [{"id": 1, "n": "b", "v": "10"}, {"id": 2, "n": "A", "v": "9"}, {"id": 3, "n": "c", "v": "-2.5"}]
        cols = [{"key": "n", "label": "N"}]
        ns: dict = {}
        exec(FileCompiler.compile_source(UiKit.source("DataTable"), file="DataTable.lynpy").python_code, ns)
        data = _run_island_js(
            UiKit.source("DataTable"),
            "DataTable.lynpy",
            f"""
const rows = {json.dumps(rows)}, cols = {json.dumps(cols)};
out.num = __pe.fn.dt_sort(rows, "v", "ASC").map(r => r.id);
out.numDesc = __pe.fn.dt_sort(rows, "v", "DESC").map(r => r.id);
out.text = __pe.fn.dt_sort(rows, "n", "ASC").map(r => r.id);
out.filter = __pe.fn.dt_filter(rows, cols, " a ").map(r => r.id);
""",
        )
        self.assertEqual(data["num"], [r["id"] for r in ns["dt_sort"](rows, "v", "ASC")])
        self.assertEqual(data["num"], [3, 2, 1])
        self.assertEqual(data["numDesc"], [1, 2, 3])
        self.assertEqual(data["text"], [r["id"] for r in ns["dt_sort"](rows, "n", "ASC")])
        self.assertEqual(data["filter"], [r["id"] for r in ns["dt_filter"](rows, cols, " a ")])

    def test_virtual_list_window_follows_scroll_state(self) -> None:
        # `step` and `visible_count` come from props only: the browser must compute them too.
        data = _run_island_js(
            UiKit.source("VirtualList"),
            "VirtualList.lynpy",
            """
const p = { rows: Array.from({ length: 1000 }, (_, i) => ({ id: i, m: 'r' + i })), columns: [{ key: 'm', label: 'M' }],
  row_height: 40, height: 400, overscan: 2, search_placeholder: '' };
const s = { top: 0, search: '', picked: -1 };
out.label0 = Object.values(registered.def.texts).map(f => f(s, p)).find(t => String(t).startsWith('Window'));
s.top = 500;
out.label500 = Object.values(registered.def.texts).map(f => f(s, p)).find(t => String(t).startsWith('Window'));
const block = Object.values(registered.def.blocks)[0](s, p);
out.blockLen = block.length;
""",
        )
        self.assertEqual(data["label0"], "Window 1–13 of 1,000")
        self.assertEqual(data["label500"], "Window 499–513 of 1,000")
        self.assertEqual(data["blockLen"], 15)


class CompilerFixesFromUiKitTest(unittest.TestCase):
    def test_static_text_after_a_dynamic_value_keeps_its_own_node(self) -> None:
        src = "def C():\n    n = state(2)\n    return <span>{n} total</span>\n"
        cf = FileCompiler.compile_source(src, file="c.lynpy")
        ns: dict = {}
        exec(cf.python_code, ns)
        html = str(ns["C"]())
        self.assertIn("<!--pe:t:0-->2<!--/pe:t:0--> total", html)

    @unittest.skipIf(NODE is None, "node not installed")
    def test_prop_only_locals_are_computed_in_the_browser(self) -> None:
        src = (
            "def scale(v):\n    return v * 10\n\n\n"
            "def C(base: int, raw: int = 0):\n"
            "    n = state(1)\n"
            "    step = max(1, base)\n"
            "    big = scale(step)\n"
            "    label = 'x' + str(raw)\n"
            "    raw = raw + 1\n"
            "    return <div><p>{n * step}</p><p>{n * big}</p><button onClick={lambda: (n := n + 1)}>+</button></div>\n"
        )
        cf = FileCompiler.compile_source(src, file="c.lynpy")
        comp = cf.components[0]
        self.assertEqual([s.name for s in comp.static_locals], ["step", "big", "label"])  # `raw` is reassigned
        data = _run_island_js(
            src,
            "c.lynpy",
            "const s = { n: 3 }, p = { base: 4 }; out.t = Object.values(registered.def.texts).map(f => f(s, p));",
        )
        self.assertEqual(data["t"], [12, 120])


if __name__ == "__main__":
    unittest.main()
