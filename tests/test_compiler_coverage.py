"""Comprehensive coverage tests for lyn.compiler (py_to_js, analyzer, py_emitter, jsx_parser, js_emitter)."""

from __future__ import annotations

import ast
import unittest

from lyn import CompileError, FileCompiler
from lyn.compiler.analyzer import Analyzer, is_browser_pure_expr
from lyn.compiler.jsx_ast import AttrNode, ComponentNode, ElementNode, ExprNode, FragmentNode, TextNode
from lyn.compiler.jsx_parser import JsxParser
from lyn.compiler.py_emitter import PyEmitter
from lyn.compiler.py_to_js import PyToJs
from lyn.runtime.component_context import ComponentContext
from lyn.runtime.context_store import ContextStore


class PyToJsCoverageTest(unittest.TestCase):
    def _eval(self, code: str, **kwargs) -> tuple[str, PyToJs]:
        t = PyToJs(**kwargs)
        tree = ast.parse(code, mode="eval")
        return t.emit_expr(tree.body), t

    def _exec(self, code: str, return_last: bool = False, **kwargs) -> tuple[str, PyToJs]:
        t = PyToJs(**kwargs)
        tree = ast.parse(code, mode="exec")
        return t.emit_statements(tree.body, return_last=return_last), t

    def test_expressions_literals_unary_binop_compare_comprehensions(self) -> None:
        t = PyToJs(state_vars={"count"}, prop_vars={"title"}, locals_set={"loc"})
        self.assertEqual(t.emit_expr(None), "null")
        self.assertEqual(t.emit_expr(ast.parse("42", mode="eval")), "42")
        # What the browser can't do is a compile error, never JS that does something else
        for unsupported in (ast.Constant(value=b"bytes"), ast.Constant(value=...),
                            ast.Starred(value=ast.Name(id="x", ctx=ast.Load()), ctx=ast.Load())):
            with self.assertRaises(CompileError):
                t.emit_expr(unsupported)
        fv = ast.FormattedValue(value=ast.Constant(value="hi"), conversion=-1, format_spec=None)
        self.assertEqual(t.emit_expr(fv), '__pe.py.fstr("hi")')

        # Unary ops + fallback
        js, _ = self._eval("+x", locals_set={"x"})
        self.assertEqual(js, "(+(x))")
        js, _ = self._eval("~x", locals_set={"x"})
        self.assertEqual(js, "(~(x))")

        # All binary ops + fallback
        for expr, expected in [
            ("a / b", "__pe.py.div(a, b)"),
            ("a // b", "__pe.py.floordiv(a, b)"),
            ("a % b", "__pe.py.mod(a, b)"),
            ("a ** b", "((a) ** (b))"),
            ("a & b", "((a) & (b))"),
            ("a | b", "__pe.py.bitor(a, b)"),  # dict | dict merges, in order
            ("a ^ b", "((a) ^ (b))"),
            ("a << b", "((a) << (b))"),
            ("a >> b", "((a) >> (b))"),
        ]:
            js, _ = self._eval(expr, locals_set={"a", "b"})
            self.assertEqual(js, expected)
        with self.assertRaises(CompileError):
            self._eval("a @ b", locals_set={"a", "b"})

        # Comparisons: <, <=, >, >=, ==, !=, is, is not, in, not in, chained
        for expr, expected in [
            ("a < b", "__pe.py.lt(a, b)"),
            ("a <= b", "__pe.py.le(a, b)"),
            ("a is b", "((a) === (b))"),
            ("a is not b", "((a) !== (b))"),
            ("a is None", "((a) == (null))"),
            ("a not in b", "(!__pe.py.contains(b, a))"),
            ("1 < a < 10", "(__pe.py.lt(1, a) && __pe.py.lt(a, 10))"),
        ]:
            js, _ = self._eval(expr, locals_set={"a", "b"})
            self.assertEqual(js, expected)

        # Comprehensions: SetComp, DictComp, GeneratorExp, tuple unpack
        js, pt = self._eval("{x for x in items}", locals_set={"items"})
        self.assertIn("__pe.py.set(", js)
        self.assertIn("set", pt.used_py)
        js, _ = self._eval("{k: v for k, v in pairs}", locals_set={"pairs"})
        self.assertIn("__pe.py.setitem(__r, k, v);", js)  # keys in the order they come

        # Empty f-strings
        self.assertEqual(t.emit_expr(ast.JoinedStr(values=[])), '""')
        self.assertEqual(t.emit_expr(ast.JoinedStr(values=[ast.Constant(value="")])), '""')

        # Named expr targeting a local (not state)
        js, pt = self._eval("(tmp := 5)", locals_set={"tmp"})
        self.assertEqual(js, "(tmp = 5)")
        with self.assertRaises(CompileError):
            self._eval("(nowhere := 5)")

        # _emit_var_ref and _emit_var_read branches
        pt2 = PyToJs(state_vars={"st"}, prop_vars={"pr"}, locals_set={"lo"}, call_runners={"run_it": 2})
        self.assertEqual(pt2._emit_var_ref("lo"), "lo")
        self.assertEqual(pt2._emit_var_ref("st"), "s.st")
        self.assertEqual(pt2._emit_var_ref("pr"), "p.pr")
        with self.assertRaises(CompileError):
            pt2._emit_var_ref("unknown")
        self.assertIn("s.__call(2", pt2._emit_var_read("run_it"))
        self.assertIn("call", pt2.used_modules)
        self.assertEqual(pt2._emit_var_read("window"), "window")
        with self.assertRaises(CompileError):
            pt2._emit_var_read("other")

    def test_statements_control_flow_assign_augassign_try_raise(self) -> None:
        t = PyToJs()
        self.assertEqual(t.emit_statements([]), "")

        code = """
pass
nonlocal nl
x: int
y: int = 10
y = 20
arr[0] = 1
obj.prop = 2
a, b = pair
a, count = pair2
while count > 0:
    if count == 3:
        continue
    elif count == 2:
        break
    else:
        count -= 1
count *= 2
count /= 2
count //= 2
count %= 3
count **= 2
count &= 1
obj.n += 1
try:
    raise ValueError("bad")
except Exception as err:
    raise err
finally:
    done = True
"""
        t = PyToJs(state_vars={"count"}, locals_set={"arr", "obj", "pair", "pair2"})
        js = t.emit_body(ast.parse(code).body)
        # A function's locals are declared once, at its top, as Python scopes them
        self.assertTrue(js.startswith("let y, a, b, err, done; "), js)
        self.assertIn("y = 10;", js)
        self.assertIn("y = 20;", js)
        self.assertIn("__pe.py.setitem(arr, 0, 1);", js)
        self.assertIn("obj.prop = 2;", js)
        self.assertIn("{ const __d1 = __pe.py.unpack(pair, 2, -1); a = __d1[0]; b = __d1[1]; }", js)
        self.assertIn("{ const __d2 = __pe.py.unpack(pair2, 2, -1); a = __d2[0]; s.count = __d2[1]; }", js)
        self.assertIn("while (__pe.py.bool(", js)
        self.assertIn("else if (__pe.py.bool(", js)
        self.assertIn("continue;", js)
        self.assertIn("break;", js)
        self.assertIn("s.count = (s.count) - (1);", js)
        self.assertIn("s.count = __pe.py.mul(s.count, 2);", js)
        self.assertIn("s.count = __pe.py.div(s.count, 2);", js)
        self.assertIn("s.count = __pe.py.floordiv(s.count, 2);", js)
        self.assertIn("s.count = __pe.py.mod(s.count, 3);", js)
        self.assertIn("s.count = (s.count) ** (2);", js)
        self.assertIn("s.count = (s.count) & (1);", js)
        self.assertIn("obj.n = __pe.py.add(obj.n, 1);", js)
        self.assertIn('throw __pe.py.exc("ValueError", ["bad"]);', js)
        self.assertIn("catch (__e3) { { err = __e3; throw err; } }", js)
        self.assertIn("finally { done = true; }", js)
        # A bare raise outside an except block, del of a name, global: compile errors
        for bad in ("raise", "del y", "global g", "with open('f') as fh:\n    pass", "import os", "class K:\n    pass",
                    "for i in xs:\n    pass\nelse:\n    pass"):
            with self.assertRaises(CompileError, msg=bad):
                PyToJs(locals_set={"y", "xs"}).emit_body(ast.parse(bad).body)

        # Tuple multi-action expression in statement & lambda handler body
        js_seq, _ = self._exec("((a := 1), foo())", locals_set={"foo", "a"})
        self.assertIn("(a = 1); foo();", js_seq)

        # Targets the browser can't assign: compile errors
        t2 = PyToJs(locals_set={"xs"})
        with self.assertRaises(CompileError):
            t2._emit_assign_target(ast.Starred(value=ast.Name(id="z", ctx=ast.Store()), ctx=ast.Store()), "1")
        with self.assertRaises(CompileError):
            t2._emit_loop_target(ast.Subscript(value=ast.Name(id="a", ctx=ast.Load()), slice=ast.Constant(0), ctx=ast.Store()))

    def test_handlers_calls_page_permissions_dom_and_jsx_vnodes(self) -> None:
        # Local lambda handlers (sync + async), call runners, fallback handler node, Page.*, Permissions.allowed, DOM receivers
        sync_lam = ast.parse("lambda v: v + 1", mode="eval").body
        async_lam = ast.parse("lambda v: save_remote(v)", mode="eval").body
        t = PyToJs(
            state_vars={"count"},
            call_runners={"do_fetch": 0},
            local_handlers={"inc_lam": sync_lam, "save_lam": async_lam},
            server_fns={"save_remote"},
            dom_vars={"el", "e"},
            locals_set={"el", "e", "perm_key"},
        )
        # call runner handler
        res_run = t.emit_handler_fn(ast.Name(id="do_fetch", ctx=ast.Load()))
        self.assertEqual(res_run["code"], "(s, p, e) => s.__call(0)")
        self.assertFalse(res_run["async"])
        # Non-Name/FunctionDef/Lambda expression passed directly to emit_handler_fn
        res_expr = t.emit_handler_fn(ast.parse("((count := 1), save_remote(count))", mode="eval").body)
        self.assertTrue(res_expr["async"])
        self.assertIn("(s.count = 1);", res_expr["code"])
        # _emit_lambda_handler_body(None)
        self.assertEqual(t._emit_lambda_handler_body(None), "")

        # Calling local lambda handlers + Page.* + Permissions.allowed + JS_NEW_CLASSES + BROWSER_GLOBALS + indirect + DOM receiver
        exprs = [
            ("inc_lam(5)", "(v) => { return __pe.py.add(v, 1); }"),
            ("save_lam(5)", "await (async (v) =>"),
            ("Page.path", "location.pathname"),
            ("Page.path()", "location.pathname"),
            ('Page.title("Hi")', '(document.title = "Hi")'),
            ("Page.title()", "document.title"),
            ('Page.head("<meta/>")', '__lyn.head("<meta/>")'),
            ("Page.head()", "null"),
            ('Page.redirect("/login")', '__lyn.navigate("/login", { replace: true })'),
            ("Page.redirect()", "null"),
            ('Permissions.allowed("tasks.edit")', '__pe.py.is_allowed("tasks.edit")'),
            ("Permissions.allowed()", '__pe.py.is_allowed("")'),
            ('URL("https://x.test")', 'new URL("https://x.test")'),
            ('parseInt("10")', 'parseInt("10")'),
            ("(lambda x: x)(42)", "((x) => (x))(42)"),
            ('e.target.get("x")', 'e.target.get("x")'),
            ('window.get("x")', 'window.get("x")'),
            ('el.remove()', 'el.remove()'),
            ('FormData().append("a", "b")', 'new FormData().append("a", "b")'),
        ]
        for code, substr in exprs:
            js = t.emit_expr(ast.parse(code, mode="eval").body)
            self.assertIn(substr, js, f"Expected {substr!r} in {js!r} for {code!r}")
        # A name the file doesn't define is a compile error, not a ReferenceError in the browser
        with self.assertRaises(CompileError):
            t.emit_expr(ast.parse("custom_unknown_fn(1, 2)", mode="eval").body)

        # emit_jsx_vnode: FragmentNode, ElementNode (permission expr, non-expr event, bool attr), ComponentNode (key str/expr, perm str/expr, bool/str/event/expr attrs, children), unknown fallback
        frag = FragmentNode(children=[TextNode("hello"), ExprNode("count")])
        self.assertEqual(t.emit_jsx_vnode(frag), '__pe.frag("hello", s.count)')

        el = ElementNode(
            tag="button",
            attrs=[
                AttrNode("permission", "expr", "perm_key", 1, 1),
                AttrNode("onClick", "string", "noop", 1, 1),
                AttrNode("disabled", "bool", True, 1, 1),
                AttrNode("id", "string", "b1", 1, 1),
            ],
            children=[TextNode("Go")],
        )
        el_js = t.emit_jsx_vnode(el)
        self.assertIn("__pe.py.is_allowed(perm_key)", el_js)
        self.assertIn('"onClick": null', el_js)
        self.assertIn('"disabled": true', el_js)

        comp1 = ComponentNode(
            name="Card",
            attrs=[
                AttrNode("key", "string", "k1", 1, 1),
                AttrNode("permission", "string", "cards.view", 1, 1),
                AttrNode("title", "string", "Hello", 1, 1),
                AttrNode("featured", "bool", True, 1, 1),
                AttrNode("onSelect", "expr", "lambda e: (count := 2)", 1, 1),
                AttrNode("size", "expr", "count", 1, 1),
            ],
            children=[TextNode("Body")],
        )
        c1_js = t.emit_jsx_vnode(comp1)
        self.assertIn('__pe.py.is_allowed("cards.view")', c1_js)
        self.assertIn('"featured": true', c1_js)
        self.assertIn('"k1"', c1_js)
        self.assertIn('__pe.frag("Body")', c1_js)

        comp2 = ComponentNode(
            name="Badge",
            attrs=[
                AttrNode("key", "expr", "count", 1, 1),
                AttrNode("permission", "expr", "perm_key", 1, 1),
            ],
            children=[],
        )
        c2_js = t.emit_jsx_vnode(comp2)
        self.assertIn("__pe.py.is_allowed(perm_key)", c2_js)
        self.assertIn("undefined, s.count)", c2_js)

        self.assertEqual(t.emit_jsx_vnode(object()), "null")


class JsxParserCoverageTest(unittest.TestCase):
    def test_valid_edge_cases_continuations_fstrings_comments_escapes(self) -> None:
        src = '''
def Edge():
    x = 1 + \\
        2
    w = 6
    s1 = f"{{escaped}} {x:{w}.2f} {r'raw'} { {'k': 1} }"
    return (
        <div title="say \\"hi\\"" data-ok>
            <!-- an HTML comment -->
            <span>{s1}</span>
            {"" if 1 < 2 else ""}
        </div>
    )
'''
        res = JsxParser(src, file="edge.lynpy").parse()
        self.assertIn("__lyn_jsx__(0)", res.python_source)
        # Verify valid Python AST
        ast.parse(res.python_source)

        # Peek out of bounds and _is_jsx_start false cases
        p = JsxParser("a < 1", file="p.lynpy")
        self.assertEqual(p._peek(999), "")
        self.assertFalse(p._is_jsx_start())  # 'a' != '<'
        p2 = JsxParser("<1", file="p2.lynpy")
        self.assertFalse(p2._is_jsx_start())  # next is digit

    def test_jsx_parser_error_paths(self) -> None:
        cases = [
            ("def A():\n    return <div class=\"a\"\n", "Expected '>' or '/>'"),
            ("def A():\n    return <div></123>\n", "Invalid JSX tag name"),
            ("def A():\n    return <div 123=\"a\" />\n", "Unexpected token"),
            ("def A():\n    return <div title=\"unterminated", "Unterminated attribute string"),
            ("def A():\n    return <div x={1 + 2", "Unterminated '{' in attribute"),
            ("def A():\n    return <div x=123 />\n", "expects a string or {expression}"),
            ("def A():\n    return <>hi</div\n", "Expected '</>' to close fragment"),
            ("def A():\n    return <div>hi</div x>\n", "Expected '>' in closing tag"),
            ("def A():\n    return <div><!-- oops", "Unterminated HTML comment"),
            ("def A():\n    return <div>{1 + 2", "Unterminated '{' in JSX expression"),
            ("def A():\n    return <div>hi", "Unclosed JSX tag <div>"),
            ("def A():\n    return <>hi", "Unclosed JSX tag <>"),
        ]
        for src, expected in cases:
            with self.assertRaises(CompileError, msg=f"Should fail for: {src!r}") as ctx:
                JsxParser(src, file="err.lynpy").parse()
            self.assertIn(expected, ctx.exception.raw_message)


class AnalyzerPyEmitterJsEmitterCoverageTest(unittest.TestCase):
    def test_is_browser_pure_expr_branches(self) -> None:
        self.assertTrue(is_browser_pure_expr(ast.parse("[x + 1 for x in items]", mode="eval"), {"items"}, set()))
        self.assertTrue(is_browser_pure_expr(ast.parse("(lambda a: a + 1)(x)", mode="eval"), {"x"}, set()))
        self.assertTrue(is_browser_pure_expr(ast.parse("True and not False or None", mode="eval"), set(), set()))
        self.assertFalse(is_browser_pure_expr(ast.parse("(x := 1)", mode="eval"), set(), set()))
        self.assertFalse(is_browser_pure_expr(ast.parse("unknown_call(1)", mode="eval"), set(), set()))
        self.assertFalse(is_browser_pure_expr(ast.parse("Db", mode="eval"), {"Db"}, set()))
        self.assertFalse(is_browser_pure_expr(ast.parse("mystery_var", mode="eval"), set(), set()))

    def test_analyzer_bare_dsl_decorators_params_and_errors(self) -> None:
        # Syntax error -> CompileError
        with self.assertRaises(CompileError):
            Analyzer("def bad(:\n    pass\n", file="syn.lynpy").analyze()

        # context() / live() / call() missing required args
        with self.assertRaises(CompileError):
            Analyzer("def C():\n    x = context()\n    return <div/>\n").analyze()
        with self.assertRaises(CompileError):
            Analyzer("def C():\n    x = live()\n    return <div/>\n").analyze()
        with self.assertRaises(CompileError):
            Analyzer("def C():\n    d, s = call()\n    return <div/>\n").analyze()

        # Bare top-level DSL statements + decorator variants + *args / kwonly
        src = """
route("/api/bare", ["POST", "PUT"])
auth(ability="manage")
rate_limit(10, 30)
service("worker")
permission("orders.write", "Write Orders", "Orders", "Allow write", "/denied", False)
admin(hidden=True)
def bare_endpoint(*args, req_kw: int, opt_kw: str = "x", **kwargs):
    return {"ok": True}

@auth
@admin
@lyn.route("/api/ns", method="DELETE")
@permission(key="k.one", description="Desc", dynamic=some_var)
@permission("")
@route()
@route(123)
@custom_dec(1)
def decorated_endpoint(a: int):
    try:
        return a
    except Exception as err:
        return str(err)

def impure_with_import():
    import os
    return os.getcwd()
"""
        an = Analyzer(src, file="dsl.lynpy")
        fa = an.analyze()
        by_name = {f.name: f for f in fa.functions}

        bare = by_name["bare_endpoint"]
        self.assertEqual(bare.route.path, "/api/bare")  # type: ignore[union-attr]
        self.assertEqual(bare.route.methods, ["POST", "PUT"])  # type: ignore[union-attr]
        self.assertEqual(bare.auth.ability, "manage")  # type: ignore[union-attr]
        self.assertEqual(bare.rate_limit.max, 10)  # type: ignore[union-attr]
        self.assertEqual(bare.rate_limit.per, 30)  # type: ignore[union-attr]
        self.assertEqual(bare.service.name, "worker")  # type: ignore[union-attr]
        self.assertTrue(bare.admin.hidden)  # type: ignore[union-attr]
        self.assertEqual(bare.permissions[0].key, "orders.write")
        self.assertEqual(bare.permissions[0].label, "Write Orders")
        self.assertEqual(bare.permissions[0].group, "Orders")
        self.assertEqual(bare.permissions[0].description, "Allow write")
        self.assertEqual(bare.permissions[0].fallback, "/denied")
        self.assertFalse(bare.permissions[0].enforce)
        self.assertEqual([p.kind for p in bare.params], ["rest", "keyreq", "keyopt", "keyrest"])

        dec = by_name["decorated_endpoint"]
        self.assertIsNotNone(dec.auth)
        self.assertIsNone(dec.auth.ability)  # type: ignore[union-attr]
        self.assertIsNotNone(dec.admin)
        self.assertFalse(dec.admin.hidden)  # type: ignore[union-attr]
        self.assertEqual(dec.route.path, "/api/ns")  # type: ignore[union-attr]
        self.assertEqual(dec.route.methods, ["DELETE"])  # type: ignore[union-attr]
        self.assertEqual(len(dec.permissions), 1)
        self.assertEqual(dec.permissions[0].key, "k.one")
        self.assertEqual(dec.permissions[0].description, "Desc")

        self.assertFalse(by_name["impure_with_import"].can_run_in_browser)

        # Direct helper checks on Analyzer
        self.assertEqual(an._slice(None), "")
        self.assertEqual(an._slice(ast.Constant(value=99)), "99")
        self.assertEqual(an._extract_str_list(ast.Constant(value=123)), ["GET"])
        # Malformed expr tolerance in JSX scanners
        bad_el = ElementNode("div", [AttrNode("onClick", "expr", "def ???", 1, 1)], [ExprNode("def ???")])
        self.assertFalse(an._jsx_contains_call(bad_el, "navigate"))
        self.assertFalse(an._jsx_has_events(ExprNode("def ???")))
        dummy_an = Analyzer("def Dummy():\n    return <div/>\n")
        dummy_comp = dummy_an.analyze().components[0]
        dummy_an._walk_jsx_for_server_calls(bad_el, {}, dummy_comp)
        # LiveVar with unparseable init_code
        from lyn.compiler.analyzer import LiveVar
        dummy_comp.live_vars.append(LiveVar(name="lv", channel_code=None, init_code="def ???", auto_expr_node=None, line=1))
        dummy_an._mark_handler_server_calls(dummy_comp, {})

    def test_full_compile_context_live_call_page_path_conditional_returns_and_client_comp(self) -> None:
        src = """
def my_dec(f):
    return f

def load_items(q: str = ""):
    return [{"id": 1, "name": q}]

def refresh_cb(x: int):
    return x + 1

@my_dec
def helper_with_star(*args, flag: bool):
    return (args, flag)

def ChildBadge(label: str, active: bool = False, children=None):
    return <span class="badge">{label}{children}</span>

@my_dec
def Dashboard(mode: str = "full", *extra, perm_expr: str = "dash.view", **rest):
    theme = context("theme", "light")
    items = live(load_items("all"))
    count = state(0)
    html_snippet = state("<b>hi</b>")
    data, status, err, loading, run_cb, progress, ignored_seventh = call(lambda x: refresh_cb(x), lazy=True)
    data2, status2, err2, loading2, run_url = call(
        "/api/ping",
        method="POST",
        headers={"X-Test": "1"},
        body={"n": count},
        credentials="include",
        lazy=False,
    )
    inc_l = lambda: (count := count + 1)
    on_go = lambda: navigate("/next", replace=True)

    def handle_all(*a, **kw):
        count += 1
        return a, kw

    def read_only():
        return count

    cur_path = Page.path()

    if mode == "empty":
        return
    elif mode == "alt":
        return <div html="<i>static</i>" />
    else:
        return (
            <section permission={perm_expr}>
                <p>{Page.path}</p>
                <div html={html_snippet} />
                <button onClick={lambda: navigate("/home")}>Home</button>
                <button onClick={inc_l}>Inc</button>
                <button onClick={handle_all}>All</button>
                <button onClick={run_cb}>RunCB</button>
                <button onClick={run_url}>RunURL</button>
                {<><span>{count}</span></>}
                {<ChildBadge key="c1" permission={perm_expr} label={f"n={count}"} active><em>!</em></ChildBadge> if count >= 0 else None}
                <ChildBadge key="c2" permission={perm_expr} label={theme} active><em>x</em></ChildBadge>
                {<span>{navigate("/inner")}</span> if False else None}
            </section>
        )
"""
        cf = FileCompiler.compile_source(src, file="dash.lynpy")
        self.assertIn("context", cf.used_modules)
        self.assertIn("live", cf.used_modules)
        self.assertIn("call", cf.used_modules)
        self.assertIn("nav", cf.used_modules)
        self.assertIn("blocks", cf.used_modules)
        self.assertIn("components", cf.used_modules)
        self.assertIn("server", cf.used_modules)
        self.assertIn("ChildBadge", cf.used_components)
        self.assertIn('(__pe.comps = __pe.comps || {})["ChildBadge@', cf.browser_components["ChildBadge"]["js"])
        self.assertIn("nav: true", cf.js_code)
        self.assertIn("context: {", cf.js_code)
        self.assertIn("headers: (s, p) =>", cf.js_code)
        self.assertIn("credentials: (s, p) =>", cf.js_code)
        self.assertIn("fn: async (s, p, x) =>", cf.js_code)

        # Execute compiled Python SSR in all 3 return branches!
        ComponentContext.reset()
        ContextStore.reset()
        ContextStore.write("theme", "dark")
        ns: dict = {}
        exec(compile(cf.python_code, "dash.lynpy", "exec"), ns)
        self.assertEqual(str(ns["Dashboard"]("empty")), "")
        self.assertIn("<i>static</i>", str(ns["Dashboard"]("alt")))
        # Unpermitted user sees empty gated section
        html_denied = str(ns["Dashboard"]("full", perm_expr="dash.view"))
        self.assertNotIn("<b>hi</b>", html_denied)
        # With empty permission key (or granted), inner section renders
        from unittest.mock import patch
        with patch("lyn.permissions.Permissions.allowed", return_value=True):
            html_full = str(ns["Dashboard"]("full"))
        self.assertIn("<b>hi</b>", html_full)
        self.assertIn("n=0", html_full)
        self.assertIn("dark", html_full)

    def test_py_emitter_edge_fallbacks(self) -> None:
        # Component returning conditional expression directly (`return <a/> if cond else <b/>`)
        src = """
def Cond(flag: bool):
    return <span>yes</span> if flag else <span>no</span>

def StarComp(*items):
    return <div>{len(items)}</div>

def StaticClick():
    return <button onClick={lambda: 1}>Hi</button>
"""
        cf = FileCompiler.compile_source(src, file="cond.lynpy")
        ns: dict = {}
        exec(compile(cf.python_code, "cond.lynpy", "exec"), ns)
        self.assertIn("<span>yes</span>", str(ns["Cond"](True)))
        self.assertIn("<div>2</div>", str(ns["StarComp"](1, 2)))

        # Direct PyEmitter edge helpers
        fa = Analyzer("def f():\n    pass\ndef C():\n    pass\n", file="e.lynpy").analyze()
        pe = PyEmitter(fa, "e")
        self.assertEqual(pe._slice(None), "")
        self.assertEqual(pe._slice(ast.Constant(value=7)), "7")
        self.assertEqual(pe._emit_jsx_python(object(), None), "__LynRawHtml('')")
        self.assertEqual(pe._find_mutated_vars(fa.functions[0].ast_node, set()), set())
        self.assertFalse(pe._expr_reactive("plain_var"))
        self.assertTrue(pe._expr_reactive("Page.path"))
        pe._reactive_names = {"x"}
        self.assertFalse(pe._expr_reactive("def ???"))
        self.assertTrue(pe._jsx_reactive_or_interactive(FragmentNode([ExprNode("x")])))
        self.assertEqual(pe._extract_live_rpc("def ???"), (None, "[]"))
        self.assertEqual(pe._extract_live_rpc("123"), (None, "[]"))

        # Empty function and component body fallback
        fa.functions[0].ast_node.body = []
        self.assertIn("pass", pe._emit_function(fa.functions[0]))
        fa.components[0].ast_node.body = []
        self.assertIn("return __LynRawHtml('')", pe._emit_component(fa.components[0]))

    def test_js_emitter_call_callback_default_lazy_and_url_default_lazy(self) -> None:
        src = """
def fetch_one():
    return 1

def fetch_two(k: str):
    return k

def Caller():
    d1, s1 = call(lambda: fetch_one())
    d2, s2 = call(lambda k: fetch_two(k))
    d3, s3 = call("/api/get")
    d4, s4 = call("/api/post", method="POST")
    return <div>{d1}{d2}{d3}{d4}</div>
"""
        cf = FileCompiler.compile_source(src, file="caller.lynpy")
        self.assertIn("lazy: false", cf.js_code)
        self.assertIn("lazy: true", cf.js_code)


if __name__ == "__main__":
    unittest.main()
