"""Emits minimal, tree-shaken JavaScript for interactive components in a .lynpy file.
Static components emit 0 bytes of JavaScript.

Everything browser code uses must compile: a helper, module constant or component local it needs that the browser
can't have is a CompileError where it is used, with the reason, rather than a name left undefined in the page.
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any

from ..errors import CompileError
from .analyzer import CALL_STATE_SLOTS, CallSpec, ComponentDef, FileAnalysis, FunctionDef, is_browser_pure_expr
from .flow import Base, Cond, Formula, Leaf, Unset, f_decided, f_or, stored_names
from .jsx_ast import parse_expression
from .py_emitter import IslandPlan
from .py_to_js import Place, PyToJs, js_local

# Decorators that keep a function on the server (its browser copy would skip them)
_SERVER_DECORATED = "it has a decorator, which the browser can't apply"


@dataclass
class JsEmitResult:
    js_code: str
    used_modules: list[str] = field(default_factory=list)
    used_py: list[str] = field(default_factory=list)
    component_js: dict[str, str] = field(default_factory=dict)
    # The components whose tags are in this file's reactive markup, with the line and column of the first
    used_components: dict[str, tuple[int, int]] = field(default_factory=dict)
    # What the browser needs to render each component of this file (see JsEmitter._browser_component)
    browser_components: dict[str, dict[str, Any]] = field(default_factory=dict)


def _module_bindings(tree: ast.Module) -> tuple[dict[str, ast.expr], dict[str, str]]:
    """Module-level constants (a name assigned once, at the top level) and the reason each other top-level name
    isn't available to browser code."""
    stores: dict[str, int] = {}
    values: dict[str, ast.expr] = {}
    reasons: dict[str, str] = {}
    for st in tree.body:
        if isinstance(st, (ast.Import, ast.ImportFrom)):
            for alias in st.names:
                name = (alias.asname or alias.name).split(".")[0]
                reasons[name] = f"{name} is imported by this file: only server code can use it"
                stores[name] = stores.get(name, 0) + 1
            continue
        if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            stores[st.name] = stores.get(st.name, 0) + 1
            if isinstance(st, ast.ClassDef):
                reasons[st.name] = f"{st.name} is a class: classes aren't supported in browser code"
            continue
        for n in ast.walk(st):
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
                stores[n.id] = stores.get(n.id, 0) + 1
        if isinstance(st, ast.Assign) and len(st.targets) == 1 and isinstance(st.targets[0], ast.Name):
            values[st.targets[0].id] = st.value
        elif isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name) and st.value is not None:
            values[st.target.id] = st.value
    consts: dict[str, ast.expr] = {}
    for name, count in stores.items():
        if name in values and count == 1:
            consts[name] = values[name]
        elif name not in reasons:
            reasons[name] = f"{name} is assigned more than once at the top of the file: only server code can use it"
    return consts, reasons


class JsEmitter:
    def __init__(self, analysis: FileAnalysis, island_plans: dict[str, IslandPlan]) -> None:
        self._analysis = analysis
        self._island_plans = island_plans
        self._used_modules: set[str] = set()
        self._used_py: set[str] = set()
        self._component_js: dict[str, str] = {}
        self._used_props: set[str] = set()
        self._uses: dict[tuple[str, Any], Formula] = {}
        self._used_fns: set[str] = set()
        self._referenced_components: dict[str, tuple[int, int]] = {}
        # (two files of a page can each have a component of the same name)
        self._mark = hashlib.sha256(analysis.raw_source.encode("utf-8")).hexdigest()[:8]
        self._component_keys = {c.name: f"{c.name}@{self._mark}" for c in analysis.components}
        self._file = analysis.file
        self._consts, self._module_reasons = _module_bindings(analysis.ast_tree)
        self._fn_by_name = {fn.name: fn for fn in analysis.functions}
        self._server_fns = {fn.name for fn in analysis.functions if fn.called_from_handlers}
        self._browser_fns: set[str] = set()
        self._unavailable: dict[str, str] = dict(self._module_reasons)
        for fn in analysis.functions:
            if fn.called_from_handlers:
                continue
            reason = self._server_only_reason(fn)
            if reason is None:
                self._browser_fns.add(fn.name)
            else:
                self._unavailable[fn.name] = f"{fn.name}() runs only on the server: {reason}"
        for name in self._browser_fns | self._server_fns:
            self._unavailable.pop(name, None)
        self._fn_args = {fn.name: fn.ast_node.args for fn in analysis.functions}
        # Helpers and constants compiled for the browser (name -> JS), as browser code first needs them
        self._compiled: dict[str, str] = {}
        self._compiling: set[str] = set()

    @staticmethod
    def _server_only_reason(fn: FunctionDef) -> str | None:
        for attr, what in (("route", "@route"), ("auth", "@auth"), ("service", "@service"), ("admin", "@admin"),
                           ("rate_limit", "@rate_limit")):
            if getattr(fn, attr) is not None:
                return f"it has {what}"
        if fn.permissions:
            return "it has @permission"
        from .analyzer import Analyzer

        if not all(Analyzer._is_cache_decorator(d) for d in fn.ast_node.decorator_list):
            return _SERVER_DECORATED
        return None

    # --- shared pieces ---

    def _trans(self, *, async_ok: bool = False, **kwargs: Any) -> PyToJs:
        return PyToJs(
            jsx_nodes=self._analysis.jsx_nodes,
            browser_fns=self._browser_fns,
            file=self._file,
            fn_args=self._fn_args,
            module_consts=set(self._consts),
            require=self._require,
            async_ok=async_ok,
            component_keys=self._component_keys,
            **kwargs,
        )

    def _parse(self, code: str, line: int) -> ast.expr:
        try:
            tree = parse_expression(code)
        except SyntaxError as exc:  # (the Analyzer reports these first)
            raise CompileError(
                exc.msg or "Python syntax error", file=self._file, line=max(1, int(line or 1)) + max(0, (exc.lineno or 1) - 1)
            ) from exc
        ast.increment_lineno(tree, max(0, int(line or 1) - 1))
        return tree.body

    def _require(self, name: str, node: ast.AST | None) -> None:
        """Compiles the helper or constant `name` for the browser, which code at `node` uses; a CompileError there
        if it can't be."""
        if name in self._compiled or name in self._compiling:
            return
        self._compiling.add(name)
        try:
            if name in self._consts:
                js = self._emit_const(name)
            else:
                js = self._emit_browser_helper(self._fn_by_name[name])
        except CompileError as inner:
            what = name if name in self._consts else f"{name}()"
            fix = "" if "state()" in inner.raw_message else ". Keep its value in state(): the page then holds it"
            raise CompileError(
                f"browser code uses {what}, which can't run in the browser: line {inner.line}: {inner.raw_message}{fix}",
                file=self._file,
                line=getattr(node, "lineno", 1) if node is not None else 1,
                col=(getattr(node, "col_offset", 0) if node is not None else 0) + 1,
            ) from inner
        finally:
            self._compiling.discard(name)
        self._compiled[name] = js

    def emit(self) -> JsEmitResult:
        component_names = {c.name for c in self._analysis.components}
        parts: list[str] = []
        for comp_name, plan in self._island_plans.items():
            js = self._emit_island(plan, component_names)
            self._component_js[comp_name] = js
            parts.append(js)
        parts[:0] = self._used_helpers()

        return JsEmitResult(
            js_code="\n".join(parts),
            used_modules=sorted(self._used_modules),
            used_py=sorted(self._used_py),
            component_js=self._component_js,
            used_components=dict(self._referenced_components),
            browser_components={c.name: self._browser_component(c) for c in self._analysis.components},
        )

    def _browser_component(self, comp: ComponentDef) -> dict[str, Any]:
        """What a page needs to render `comp` in the browser, when markup there has its tag: its code (__pe.comps[key])
        with the helpers that calls, and the components in its own markup ("uses"); or "why" the browser can't have it.
        Pages get it only when some markup on them uses it (see browser_components.py)."""
        why = self._not_rendered(comp.name)
        if why is not None:
            return {"why": why}
        own = JsEmitter(self._analysis, {})  # (with helpers and needs of its own)
        try:
            js = own._emit_client_component_template(comp, {c.name for c in self._analysis.components})
        except CompileError as exc:
            return {"why": f"has code that can't run there: {exc.raw_message}, at {exc.file}:{exc.line}"}
        js = "\n".join([*own._used_helpers(), js])
        # The file that uses it can have other helpers of the same names
        js = re.sub(r"__pe\.fn\.(\w+)", rf"__pe.fn.{comp.name}${self._mark}$\1", js)
        return {
            "js": js,
            "key": self._component_keys[comp.name],
            "permissions": [p.key for p in comp.permissions if p.enforce],
            "modules": sorted(own._used_modules),
            "py": sorted(own._used_py),
            "uses": dict(own._referenced_components),
        }

    def _used_helpers(self) -> list[str]:
        # Pure Python helpers and module constants compiled to JS (`__pe.fn.<name>`): those the code above uses, and
        # the ones they use, in the file's order (a constant may call a helper above it, as it does in Python).
        order = [st for st in self._analysis.ast_tree.body]
        names_in_order: list[str] = []
        for st in order:
            if isinstance(st, ast.FunctionDef):
                names_in_order.append(st.name)
            elif isinstance(st, ast.Assign) and len(st.targets) == 1 and isinstance(st.targets[0], ast.Name):
                names_in_order.append(st.targets[0].id)
            elif isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name):
                names_in_order.append(st.target.id)
        return [self._compiled[n] for n in dict.fromkeys(names_in_order) if n in self._compiled]

    def _emit_browser_helper(self, fn: FunctionDef) -> str:
        trans = self._trans(component_names={c.name for c in self._analysis.components}, unavailable=self._unavailable)
        trans._server_fns = set(self._server_fns)
        params, prelude = trans._signature(fn.ast_node.args, fn.ast_node)
        body = prelude + trans.emit_body(fn.ast_node.body, return_last=False, args=fn.ast_node.args)
        self._merge_usage(trans)
        return f"__pe.fn.{fn.name} = function({', '.join(params)}) {{ {body} }};"

    def _emit_const(self, name: str) -> str:
        trans = self._trans(component_names={c.name for c in self._analysis.components}, unavailable=self._unavailable)
        trans._server_fns = set(self._server_fns)
        js = trans.emit_expr(self._consts[name])
        self._merge_usage(trans)
        return f"__pe.fn.{name} = {js};"

    def _emit_client_component_template(self, comp: ComponentDef, component_names: set[str]) -> str:
        prop_vars = {p.name for p in comp.params} | {"children"}
        trans = self._trans(
            prop_vars=prop_vars, component_names=component_names, unavailable=self._unavailable
        )
        trans._server_fns = set(self._server_fns)
        body = trans.emit_body(comp.ast_node.body, return_last=False)
        body = self._emit_defaults(comp, trans) + body
        self._merge_usage(trans)
        return (
            f"(__pe.comps = __pe.comps || {{}})[{json.dumps(self._component_keys[comp.name])}] = "
            f"{{ name: {json.dumps(comp.name)}, render: (s, p) => {{ {body} }} }};"
        )

    @staticmethod
    def _emit_defaults(comp: ComponentDef, trans: PyToJs) -> str:
        """The parameters the component reads and its tag left out get their defaults, as on the server."""
        args = comp.ast_node.args
        named = [*args.posonlyargs, *args.args]
        pairs = [*zip(named[len(named) - len(args.defaults):], args.defaults), *zip(args.kwonlyargs, args.kw_defaults)]
        given = {a.arg: node for a, node in pairs if node is not None and a.arg in trans.used_props}
        js = {name: trans.emit_expr(node) for name, node in given.items()}
        children = js.pop("children", None)
        fields = ", ".join(f"{json.dumps(name)}: {value}" for name, value in js.items())
        return (f"p = {{ {fields}, ...p }}; " if js else "") + (f"p = {{ ...p, children: p.children ?? {children} }}; " if children else "")

    @staticmethod
    def _computed_on_server(comp: ComponentDef, name: str) -> str:
        return (
            f"{name} is computed when the server renders <{comp.name}> (it is assigned more than once, "
            "or from something the browser doesn't have), so the browser can't recompute it for markup "
            f"that changes. Keep it in state() ({name} = state(...)) or compute it in the markup"
        )

    def _server_only(self, comp: ComponentDef, name: str, v: Any) -> str | None:
        """Why the browser can't compute a local that doesn't depend on state (a value of compiler/flow.py): it reads
        something only the server has."""

        def pure(x: Any) -> bool:
            if isinstance(x, Base):
                return x.kind in ("prop", "state")
            if isinstance(x, Cond):
                return pure(x.then) and pure(x.orelse)
            if isinstance(x, Leaf):
                known = {n for n, _, _ in comp.flow.reader.reads(x.expr) if n in x.env and pure(x.env[n])}  # type: ignore[union-attr]
                return is_browser_pure_expr(x.expr, known | set(self._consts), self._browser_fns)
            return isinstance(x, Unset)

        return None if pure(v) else self._computed_on_server(comp, name)

    def _not_rendered(self, name: str) -> str | None:
        """Why the browser can't render a component inside markup that changes; None when it can."""
        comp = next((c for c in self._analysis.components if c.name == name), None)
        if comp is None:
            return None  # (another file's: checked when the project is put together)
        if comp.is_interactive:
            return "has state or handlers of its own"
        if len(comp.ast_node.decorator_list) > len(comp.permissions):
            return "has a decorator, which only the server applies"
        if any(p.enforce and p.fallback for p in comp.permissions):
            return "has a @permission with a fallback, which only the server renders"
        return None

    def _emit_island(self, plan: IslandPlan, component_names: set[str]) -> str:
        comp = plan.component
        self._used_props = set()
        self._uses = {}

        state_vars: set[str] = set()
        for sv in comp.state_vars:
            state_vars.add(sv.name)
        for cv in comp.context_vars:
            state_vars.add(cv.name)
        for lv in comp.live_vars:
            state_vars.add(lv.name)
        for cs in comp.call_specs:
            for slot in CALL_STATE_SLOTS:
                if slot in cs.vars:
                    state_vars.add(cs.vars[slot])

        flow = comp.flow
        assert flow is not None  # (every interactive component has one)
        prop_vars = {p.name for p in comp.params}
        local_handlers = {lh.name: lh.node for lh in comp.local_handlers}
        call_runners = {cs.vars["run"]: idx for idx, cs in enumerate(comp.call_specs) if "run" in cs.vars}
        # (what isn't in scope where the code is, such as a local of a nested function)
        unavailable = dict(self._unavailable)
        for name, _ in stored_names(comp.ast_node.body):
            if name not in state_vars and name not in local_handlers and name not in call_runners:
                unavailable[name] = self._computed_on_server(comp, name)

        def make_trans(async_ok: bool = False, at: dict[str, Any] | None = None) -> PyToJs:
            """For code at a binding `at` of the plan, or for the component as a whole."""
            at = at or {}
            env = at.get("env", flow.final)
            place = Place(flow, env, at.get("handler_env", env), f_decided(at.get("guard", True)))
            return self._trans(
                async_ok=async_ok,
                state_vars=state_vars,
                prop_vars=prop_vars,
                local_handlers=local_handlers,
                call_runners=call_runners,
                server_fns=self._server_fns,
                component_names=component_names,
                unavailable=unavailable,
                place=place,
                server_only=lambda name, v: self._server_only(comp, name, v),
                renders=self._not_rendered,
            )

        def_fields: list[str] = []

        # 1. Context bindings
        if comp.context_vars:
            self._used_modules.add("context")
            ctx_entries: list[str] = []
            for cv in comp.context_vars:
                t = make_trans()
                k_js = t.emit_expr(cv.key_node)
                self._merge_usage(t)
                ctx_entries.append(f"{json.dumps(cv.name)}: {k_js}")
            def_fields.append(f"context: {{ {', '.join(ctx_entries)} }}")

        # 2. Live subscriptions
        if comp.live_vars:
            self._used_modules.add("live")

        # 3. Reactive call() specs
        if comp.call_specs:
            self._used_modules.add("call")
            declared = {id(st): flow.guard_at(st) for st in comp.ast_node.body}
            by_line = {st.lineno: declared[id(st)] for st in comp.ast_node.body if isinstance(st, ast.Assign)}
            call_entries = [
                self._emit_call_spec_js(
                    cs, lambda async_ok=False, g=by_line.get(cs.line, True): make_trans(async_ok, {"guard": g}),
                    by_line.get(cs.line, True),
                )
                for cs in comp.call_specs
            ]
            def_fields.append(f"calls: [{', '.join(call_entries)}]")

        # 4. Event listeners (including onMount)
        if plan.events:
            ev_entries: list[str] = []
            for ev in plan.events:
                t = make_trans(True, ev)
                res = t.emit_handler_fn(
                    self._parse(ev["code"], ev.get("line", 1)), default_param="el" if ev["event"] == "mount" else "e"
                )
                self._merge_usage(t)
                ev_entries.append(f"{{ el: {ev['el']}, event: {json.dumps(ev['event'])}, fn: {res['code']} }}")
            def_fields.append(f"events: [{', '.join(ev_entries)}]")

        # 5. Text bindings
        if plan.texts:
            txt_entries: list[str] = []
            for tb in plan.texts:
                t = make_trans(at=tb)
                expr_js = t.emit_expr(self._parse(tb["code"], tb.get("line", 1)))
                self._merge_usage(t)
                txt_entries.append(f"{json.dumps(str(tb['slot']))}: (s, p) => ({expr_js})")
            def_fields.append(f"texts: {{ {', '.join(txt_entries)} }}")

        # 6. Attribute bindings
        if plan.attrs:
            attr_entries: list[str] = []
            for ab in plan.attrs:
                t = make_trans(at=ab)
                expr_js = t.emit_expr(self._parse(ab["code"], ab.get("line", 1)))
                self._merge_usage(t)
                attr_entries.append(
                    f"{{ el: {ab['el']}, attr: {json.dumps(ab['attr'])}, fn: (s, p) => ({expr_js}) }}"
                )
            def_fields.append(f"attrs: [{', '.join(attr_entries)}]")

        # 7. Dynamic JSX blocks
        if plan.blocks:
            self._used_modules.add("blocks")
            blk_entries: list[str] = []
            for bb in plan.blocks:
                t = make_trans(at=bb)
                if "tree" in bb:  # what the component returns
                    expr_js = t.emit_root(bb["tree"])
                else:
                    expr_js = t.emit_expr(self._parse(bb["code"], bb.get("line", 1)))
                self._merge_usage(t)
                blk_entries.append(f"{json.dumps(str(bb['slot']))}: (s, p) => ({expr_js})")
            def_fields.append(f"blocks: {{ {', '.join(blk_entries)} }}")

        # 8. Reactive Page.* bindings
        if comp.page_bindings:
            page_entries: list[str] = []
            for pb in comp.page_bindings:
                t = make_trans()
                expr_js = t.emit_head(pb.tree) if pb.kind == "head" else t.emit_root(pb.tree)
                self._merge_usage(t)
                page_entries.append(f"{{ kind: {json.dumps(pb.kind)}, fn: (s, p) => ({expr_js}) }}")
            def_fields.append(f"page: [{', '.join(page_entries)}]")

        # 9. Navigation subscription (`Page.path`)
        if comp.uses_page_path:
            self._used_modules.add("nav")
            def_fields.append("nav: true")

        if comp.uses_server:
            self._used_modules.add("server")
        if comp.uses_nav:
            self._used_modules.add("nav")

        plan.used_props = {name: True for name in sorted(self._used_props)}
        plan.uses = self._uses
        # In lyn.guard(): an exception in this component's code is reported with its name, and the components after
        # it on the page (in this file and in the others the page's script holds) still register and hydrate
        name = json.dumps(comp.name)
        return f"__lyn.guard({name}, () => {{ __lyn.register({name}, {{ {', '.join(def_fields)} }}); }});"

    def _emit_call_spec_js(self, cs: CallSpec, make_trans: Any, guard: Formula = True) -> str:
        """`guard`: the server's decisions under which the component comes to the call(). Where it didn't, the call
        must not start by itself."""
        vars_dict = {js_slot: cs.vars[slot] for slot, js_slot in CALL_STATE_SLOTS.items() if slot in cs.vars}
        fields = [f"vars: {json.dumps(vars_dict)}"]

        if cs.is_callback and isinstance(cs.target_node, ast.Lambda):
            t = make_trans(async_ok=True)
            cb = cs.target_node
            params = t._params(cb.args, cb)
            arg_list = ", ".join(["s", "p", *params])
            body_js = f"return {t.emit_expr(cb.body)};"
            self._merge_usage(t)
            fields.append(f"fn: async ({arg_list}) => {{ {body_js} }}")

            default_lazy = bool(cb.args.args)
            if "lazy" in cs.options:
                tl = make_trans()
                fields.append(f"lazy: (s, p) => ({tl.emit_expr(cs.options['lazy']['node'])})")
                self._merge_usage(tl)
            else:
                fields.append(f"lazy: {'true' if default_lazy else 'false'}")
        else:
            tu = make_trans()
            fields.append(f"url: (s, p) => ({tu.emit_expr(cs.target_node)})")
            self._merge_usage(tu)

            method_val = "GET"
            if "method" in cs.options:
                tm = make_trans()
                mnode = cs.options["method"]["node"]
                fields.append(f"method: (s, p) => ({tm.emit_expr(mnode)})")
                self._merge_usage(tm)
                if isinstance(mnode, ast.Constant) and isinstance(mnode.value, str):
                    method_val = mnode.value.upper()

            for opt in ("headers", "body", "credentials"):
                if opt in cs.options:
                    to = make_trans()
                    fields.append(f"{opt}: (s, p) => ({to.emit_expr(cs.options[opt]['node'])})")
                    self._merge_usage(to)

            if "lazy" in cs.options:
                tl = make_trans()
                fields.append(f"lazy: (s, p) => ({tl.emit_expr(cs.options['lazy']['node'])})")
                self._merge_usage(tl)
            else:
                fields.append(f"lazy: {'true' if method_val != 'GET' else 'false'}")

        guard = f_decided(guard)
        if guard is not True:
            lazy = next(i for i, f in enumerate(fields) if f.startswith("lazy: "))
            js = fields[lazy].removeprefix("lazy: ").removeprefix("(s, p) => ")
            tg = make_trans()
            tg._place.guard = True
            fields[lazy] = f"lazy: (s, p) => (!{tg.emit_formula(guard)} || {js})"
            self._merge_usage(tg)

        return f"{{ {', '.join(fields)} }}"

    def _merge_usage(self, trans: PyToJs) -> None:
        self._used_py.update(trans.used_py)
        self._used_props.update(trans.used_props)
        for what, guard in trans.uses.items():
            self._uses[what] = f_or(self._uses.get(what, False), guard)
        self._used_fns.update(trans.used_fns)
        self._used_modules.update(trans.used_modules)
        for name, place in trans.used_components.items():
            self._referenced_components.setdefault(name, place)


__all__ = ["JsEmitter", "JsEmitResult", "js_local"]
