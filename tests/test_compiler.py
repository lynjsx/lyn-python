"""Compiler, JSX parser, Python-to-JS transpiler, and browser runtime JS tests."""

from __future__ import annotations

import json
import subprocess
import unittest

from lyn import BrowserRuntime, CompileError, FileCompiler
from lyn.runtime.component_context import ComponentContext
from lyn.runtime.raw_html import RawHtml


class CompilerTest(unittest.TestCase):
    def test_static_component_emits_zero_js(self) -> None:
        src = """
def Hero(title: str):
    return (
        <section class="hero">
            <h1>{title}</h1>
            <p>Zero JS shipped!</p>
        </section>
    )
"""
        cf = FileCompiler.compile_source(src, file="hero.lynpy")
        self.assertEqual(cf.js_code, "")
        self.assertEqual(cf.used_modules, [])
        self.assertEqual(cf.used_py, [])
        self.assertEqual(len(cf.components), 1)
        self.assertFalse(cf.components[0].is_interactive)

        ns: dict = {}
        exec(compile(cf.python_code, "hero.lynpy", "exec"), ns)
        html = str(ns["Hero"]("Hello <World>"))
        self.assertIn("<h1>Hello &lt;World&gt;</h1>", html)
        self.assertNotIn("data-pe-id", html)

    def test_interactive_component_state_walrus_and_local_def(self) -> None:
        src = """
def save_count(n: int) -> int:
    return n * 2

def format_label(n: int) -> str:
    return f"Count: {n}"

def Counter(initial: int = 1):
    count = state(initial)
    saved = state(0)
    doubled = count * 2
    Page.title(f"Counter ({count})")

    def inc():
        count += 1

    def persist():
        saved = save_count(count)

    return (
        <div class="counter">
            <span>{format_label(count)} ({doubled})</span>
            <button onClick={lambda: (count := max(0, count - 1))}>-</button>
            <button onClick={inc}>+</button>
            <button onClick={persist}>Save</button>
            {<p>Saved: {saved}</p> if saved > 0 else None}
        </div>
    )
"""
        cf = FileCompiler.compile_source(src, file="counter.lynpy")
        self.assertTrue(cf.components[0].is_interactive)
        self.assertIn("server", cf.used_modules)
        self.assertIn("blocks", cf.used_modules)
        self.assertIn("__pe.fn.format_label", cf.js_code)
        self.assertIn('await __lyn.callServer("save_count"', cf.js_code)
        self.assertIn("nonlocal count", cf.python_code)
        self.assertIn("nonlocal saved", cf.python_code)

        # Render SSR
        ComponentContext.reset()
        ns: dict = {}
        exec(compile(cf.python_code, "counter.lynpy", "exec"), ns)
        html = str(ns["Counter"](3))
        self.assertIn('data-pe-id="i1"', html)
        self.assertIn('data-pe-comp="Counter"', html)
        self.assertIn("Count: 3", html)
        self.assertIn("<!--pe:t:1-->6", html)
        self.assertIn('data-pe-state="i1"', html)

    def test_decorators_route_auth_rate_limit_service(self) -> None:
        src = """
@route("/api/orders/{order_id}", methods=["GET", "POST"])
@auth("billing")
@rate_limit(max=15, per=30)
@service("billing")
def handle_order(order_id: int):
    return {"id": order_id}
"""
        cf = FileCompiler.compile_source(src, file="orders.lynpy")
        fn = cf.functions[0]
        self.assertEqual(fn.name, "handle_order")
        self.assertIsNotNone(fn.route)
        self.assertEqual(fn.route.path, "/api/orders/{order_id}")  # type: ignore[union-attr]
        self.assertEqual(fn.route.methods, ["GET", "POST"])  # type: ignore[union-attr]
        self.assertEqual(fn.auth.ability, "billing")  # type: ignore[union-attr]
        self.assertEqual(fn.rate_limit.max, 15)  # type: ignore[union-attr]
        self.assertEqual(fn.rate_limit.per, 30)  # type: ignore[union-attr]
        self.assertEqual(fn.service.name, "billing")  # type: ignore[union-attr]

    def test_jsx_parser_handles_comparisons_fstrings_and_fragments(self) -> None:
        src = """
def CompareView(a: int, b: int):
    flag = a < b and b > 0
    msg = f"val={a:.2f} < {b}"
    return (
        <>
            <p>{msg}</p>
            {<span>ok</span> if a < b else <span>no</span>}
        </>
    )
"""
        cf = FileCompiler.compile_source(src, file="cmp.lynpy")
        ns: dict = {}
        exec(compile(cf.python_code, "cmp.lynpy", "exec"), ns)
        html = str(ns["CompareView"](2, 5))
        self.assertIn("val=2.00 &lt; 5", html)
        self.assertIn("<span>ok</span>", html)

    def test_security_safe_url_css_and_html_attr(self) -> None:
        self.assertEqual(RawHtml.safe_url("https://lynjsx.com"), "https://lynjsx.com")
        self.assertEqual(RawHtml.safe_url("javascript:alert(1)"), "about:blank")
        self.assertEqual(RawHtml.safe_url("data:text/html,<script>x</script>"), "about:blank")
        self.assertEqual(RawHtml.safe_url("data:image/png;base64,AAA"), "data:image/png;base64,AAA")
        self.assertEqual(RawHtml.attr("draggable", True), ' draggable="true"')
        self.assertEqual(RawHtml.attr("aria-expanded", False), ' aria-expanded="false"')
        self.assertEqual(RawHtml.attr("class", ["a", "", "b"]), ' class="a b"')
        self.assertEqual(RawHtml.attr("class", {"btn": True, "off": False}), ' class="btn"')
        self.assertIn('style="font-size:14px"', RawHtml.attr("style", {"fontSize": "14px"}))

    def test_compile_errors_report_exact_file_and_line(self) -> None:
        with self.assertRaises(CompileError) as ctx:
            FileCompiler.compile_source("def Bad():\n    return <div><span></div>\n", file="bad.lynpy")
        self.assertEqual(ctx.exception.file, "bad.lynpy")
        self.assertIn("Mismatched closing tag", ctx.exception.raw_message)

        with self.assertRaises(CompileError) as ctx2:
            FileCompiler.compile_source('def Bad():\n    return <div html={"<b>hi</b>"}>child</div>\n', file="html.lynpy")
        self.assertIn("cannot have children", ctx2.exception.raw_message)

    def test_browser_py_stdlib_and_emitted_js_execute_in_node(self) -> None:
        src = """
def ProductCard(name: str, price: float):
    qty = state(2)
    tags = state(["python", "lyn", "fast"])
    upper_tags = [t.upper() for t in tags if len(t) > 3]
    summary = f"{name}: {qty} x {price:.2f} = {qty * price:.2f}"
    return (
        <article>
            <h2>{summary}</h2>
            <ul>{[<li key={t}>{t}</li> for t in upper_tags]}</ul>
            <button onClick={lambda: (qty := qty + 1)}>+</button>
        </article>
    )
"""
        cf = FileCompiler.compile_source(src, file="product.lynpy")
        py_bundle = BrowserRuntime.py_bundle_for(
            list(set(cf.used_py) | {"bool", "eq", "contains", "slice", "fmt", "sorted", "join", "split", "range"})
        )
        script = f"""
const window = globalThis;
const __pe = {{ php: {{}}, fn: {{}}, h: (tag, attrs, ...kids) => ({{ tag, attrs, kids }}), frag: (...k) => k }};
let registered = null;
const __lyn = {{ register: (name, def) => {{ registered = {{ name, def }}; }}, guard: (name, fn) => fn() }};
{py_bundle}
{cf.js_code}
const s = {{ qty: 3, tags: ["py", "python", "lynpy"] }};
const p = {{ name: "Widget", price: 12.5 }};
const out = {{
  registeredName: registered.name,
  summary: registered.def.texts["0"](s, p),
  listLen: registered.def.blocks["0"](s, p).length,
  firstTag: registered.def.blocks["0"](s, p)[0].kids[0],
  emptyListFalsy: __pe.py.bool([]) === false,
  emptyDictFalsy: __pe.py.bool({{}}) === false,
  deepEq: __pe.py.eq([1, {{a: 2}}], [1, {{a: 2}}]) === true,
  sliceRev: __pe.py.slice("lynpy", null, null, -1),
  fmtMoney: __pe.py.fmt(1234.5, ",.2f"),
  sortedDesc: __pe.py.sorted([3, 1, 2], null, true),
}};
registered.def.events[0].fn(s, p, {{}});
out.afterClickQty = s.qty;
console.log(JSON.stringify(out));
"""
        res = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
        data = json.loads(res.stdout)
        self.assertEqual(data["registeredName"], "ProductCard")
        self.assertEqual(data["summary"], "Widget: 3 x 12.50 = 37.50")
        self.assertEqual(data["listLen"], 2)
        self.assertEqual(data["firstTag"], "PYTHON")
        self.assertTrue(data["emptyListFalsy"])
        self.assertTrue(data["emptyDictFalsy"])
        self.assertTrue(data["deepEq"])
        self.assertEqual(data["sliceRev"], "ypnyl")
        self.assertEqual(data["fmtMoney"], "1,234.50")
        self.assertEqual(data["sortedDesc"], [3, 2, 1])
        self.assertEqual(data["afterClickQty"], 4)

    def test_list_comp_loop_var_does_not_shadow_handler_params(self) -> None:
        src = """
def Demo():
    items = state([{"id": 10, "name": "Sencha"}, {"id": 20, "name": "Matcha"}])
    picked = state(0)
    def pick(item_id):
        picked = item_id
    return (
        <div>
            {[
                <button key={p["id"]} onClick={lambda: pick(p["id"])}>{p["name"]}</button>
                for p in items
            ]}
            <span>{picked}</span>
        </div>
    )
"""
        cf = FileCompiler.compile_source(src, file="shadow_demo.lynpy")
        self.assertIn("const $p of", cf.js_code)
        self.assertIn("__pe.py.getitem($p", cf.js_code)
        script = f"""
const __pe = {{
  py: {{
    list: (x) => Array.isArray(x) ? x : Array.from(x || []),
    getitem: (o, k) => o[k],
  }},
  h: (tag, props, ...children) => ({{ tag, props, children }}),
}};
let reg = null;
const __lyn = {{ register: (name, def) => {{ reg = def; }}, guard: (name, fn) => fn() }};
{cf.js_code}
const s = {{ items: [{{id: 10, name: "Sencha"}}, {{id: 20, name: "Matcha"}}], picked: 0 }};
const p = {{}};
const nodes = reg.blocks["0"](s, p);
nodes[1].props.onClick(s, p, {{}});
console.log(JSON.stringify({{ picked: s.picked }}));
"""
        res = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(res.stdout)["picked"], 20)

    def test_lambda_loop_and_multi_param_handler_no_shadow(self) -> None:
        src = """
def HandlerDemo():
    val = state(0)
    def multi(p, extra):
        val = p + extra
    return (
        <div>
            <button onClick={multi}>Run</button>
            <button onClick={lambda p, extra: multi(p, extra)}>Run2</button>
            <span>{val}</span>
        </div>
    )
"""
        cf = FileCompiler.compile_source(src, file="handler_demo.lynpy")
        self.assertIn("(s, p, $p, extra) =>", cf.js_code)


if __name__ == "__main__":
    unittest.main()
