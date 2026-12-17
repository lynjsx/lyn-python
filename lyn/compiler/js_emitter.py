"""Emits minimal, tree-shaken JavaScript for interactive components in a .lynpy file.
Static components emit 0 bytes of JavaScript.
"""

from __future__ import annotations

import ast
import json
from dataclasses import dataclass, field
from typing import Any

from .analyzer import CallSpec, ComponentDef, FileAnalysis, FunctionDef, is_browser_pure_expr
from .py_emitter import IslandPlan
from .py_to_js import PyToJs


@dataclass
class JsEmitResult:
    js_code: str
    used_modules: list[str] = field(default_factory=list)
    used_py: list[str] = field(default_factory=list)
    component_js: dict[str, str] = field(default_factory=dict)


class JsEmitter:
    def __init__(self, analysis: FileAnalysis, island_plans: dict[str, IslandPlan]) -> None:
        self._analysis = analysis
        self._island_plans = island_plans
        self._used_modules: set[str] = set()
        self._used_py: set[str] = set()
        self._component_js: dict[str, str] = {}
        self._used_props: set[str] = set()
        self._used_fns: set[str] = set()
        self._referenced_components: set[str] = set()

    def emit(self) -> JsEmitResult:
        server_fns: set[str] = set()
        browser_fns: set[str] = set()
        for fn in self._analysis.functions:
            if fn.called_from_handlers:
                server_fns.add(fn.name)
            elif fn.can_run_in_browser:
                browser_fns.add(fn.name)
        component_names = {c.name for c in self._analysis.components}
        comp_by_name = {c.name: c for c in self._analysis.components}

        parts: list[str] = []

        island_chunks: list[str] = []
        for comp_name, plan in self._island_plans.items():
            js = self._emit_island(plan, server_fns, browser_fns, component_names)
            self._component_js[comp_name] = js
            island_chunks.append(js)

        # Emit client component templates for any same-file stateless components rendered inside dynamic blocks
        for cname in sorted(self._referenced_components):
            cdef = comp_by_name.get(cname)
            # One with a guard or another decorator stays on the server: the browser would skip it, and show the markup.
            guarded = cdef is not None and (cdef.auth or cdef.rate_limit or cdef.permissions or cdef.ast_node.decorator_list)
            if cdef is not None and not cdef.is_interactive and not guarded:
                parts.append(self._emit_client_component_template(cdef, browser_fns, component_names))

        parts.extend(island_chunks)

        # Pure Python helpers compiled to JS (`__pe.fn.<name>`): those the code above calls, and the ones they call.
        # One that only server code uses stays there, with whatever key or rule is written in it.
        helpers: dict[str, str] = {}
        while missing := self._used_fns - helpers.keys():
            for fn in self._analysis.functions:
                if fn.name in missing:
                    helpers[fn.name] = self._emit_browser_helper(fn, browser_fns)
        parts[:0] = [helpers[fn.name] for fn in self._analysis.functions if fn.name in helpers]

        return JsEmitResult(
            js_code="\n".join(parts),
            used_modules=sorted(self._used_modules),
            used_py=sorted(self._used_py),
            component_js=self._component_js,
        )

    def _emit_browser_helper(self, fn: FunctionDef, browser_fns: set[str]) -> str:
        params = [p.name for p in fn.params]
        trans = PyToJs(
            jsx_nodes=self._analysis.jsx_nodes,
            browser_fns=browser_fns,
            locals_set=set(params),
        )
        body = trans.emit_statements(fn.ast_node.body, return_last=False)
        self._merge_usage(trans)
        return f"__pe.fn.{fn.name} = function({', '.join(params)}) {{ {body} }};"

    def _emit_client_component_template(
        self, comp: ComponentDef, browser_fns: set[str], component_names: set[str]
    ) -> str:
        prop_vars = {p.name for p in comp.params} | {"children"}
        trans = PyToJs(
            jsx_nodes=self._analysis.jsx_nodes,
            prop_vars=prop_vars,
            browser_fns=browser_fns,
            component_names=component_names,
        )
        body = trans.emit_statements(comp.ast_node.body, return_last=False)
        self._merge_usage(trans)
        return (
            f"(__pe.comps = __pe.comps || {{}})[{json.dumps(comp.name)}] = "
            f"{{ name: {json.dumps(comp.name)}, render: (s, p) => {{ {body} }} }};"
        )

    def _emit_island(
        self,
        plan: IslandPlan,
        server_fns: set[str],
        browser_fns: set[str],
        component_names: set[str],
    ) -> str:
        comp = plan.component
        self._used_props: set[str] = set()

        state_vars: set[str] = set()
        for sv in comp.state_vars:
            state_vars.add(sv.name)
        for cv in comp.context_vars:
            state_vars.add(cv.name)
        for lv in comp.live_vars:
            state_vars.add(lv.name)
        for cs in comp.call_specs:
            for slot in ("data", "status", "error", "loading", "progress"):
                if slot in cs.vars:
                    state_vars.add(cs.vars[slot])

        prop_vars = {p.name for p in comp.params}
        # Props and constants the browser recomputes itself, in source order so each may use the ones before.
        static_vars: dict[str, ast.AST] = {}
        for sl in comp.static_locals:
            if is_browser_pure_expr(sl.expr_node, prop_vars | set(static_vars), browser_fns):
                static_vars[sl.name] = sl.expr_node
        derived_vars = {**static_vars, **{d.name: d.expr_node for d in comp.derived_vars}}
        local_handlers = {lh.name: lh.node for lh in comp.local_handlers}
        call_runners = {cs.vars["run"]: idx for idx, cs in enumerate(comp.call_specs) if "run" in cs.vars}

        def make_trans() -> PyToJs:
            return PyToJs(
                jsx_nodes=self._analysis.jsx_nodes,
                state_vars=state_vars,
                derived_vars=derived_vars,
                prop_vars=prop_vars,
                local_handlers=local_handlers,
                call_runners=call_runners,
                server_fns=server_fns,
                browser_fns=browser_fns,
                component_names=component_names,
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
            call_entries = [self._emit_call_spec_js(cs, make_trans) for cs in comp.call_specs]
            def_fields.append(f"calls: [{', '.join(call_entries)}]")

        # 4. Event listeners (including onMount)
        if plan.events:
            ev_entries: list[str] = []
            for ev in plan.events:
                t = make_trans()
                tree = ast.parse(ev["code"], mode="eval")
                res = t.emit_handler_fn(tree.body, default_param="el" if ev["event"] == "mount" else "e")
                self._merge_usage(t)
                ev_entries.append(f"{{ el: {ev['el']}, event: {json.dumps(ev['event'])}, fn: {res['code']} }}")
            def_fields.append(f"events: [{', '.join(ev_entries)}]")

        # 5. Text bindings
        if plan.texts:
            txt_entries: list[str] = []
            for tb in plan.texts:
                t = make_trans()
                tree = ast.parse(tb["code"], mode="eval")
                expr_js = t.emit_expr(tree.body)
                self._merge_usage(t)
                txt_entries.append(f"{json.dumps(str(tb['slot']))}: (s, p) => ({expr_js})")
            def_fields.append(f"texts: {{ {', '.join(txt_entries)} }}")

        # 6. Attribute bindings
        if plan.attrs:
            attr_entries: list[str] = []
            for ab in plan.attrs:
                t = make_trans()
                tree = ast.parse(ab["code"], mode="eval")
                expr_js = t.emit_expr(tree.body)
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
                t = make_trans()
                tree = ast.parse(bb["code"], mode="eval")
                expr_js = t.emit_expr(tree.body)
                self._merge_usage(t)
                blk_entries.append(f"{json.dumps(str(bb['slot']))}: (s, p) => ({expr_js})")
            def_fields.append(f"blocks: {{ {', '.join(blk_entries)} }}")

        # 8. Reactive Page.* bindings
        if comp.page_bindings:
            page_entries: list[str] = []
            for pb in comp.page_bindings:
                t = make_trans()
                expr_js = t.emit_expr(pb.expr_node)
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
        return f"__lyn.register({json.dumps(comp.name)}, {{ {', '.join(def_fields)} }});"

    def _emit_call_spec_js(self, cs: CallSpec, make_trans: Any) -> str:
        vars_dict = {slot: cs.vars[slot] for slot in ("data", "status", "error", "loading", "progress") if slot in cs.vars}
        fields = [f"vars: {json.dumps(vars_dict)}"]

        if cs.is_callback and isinstance(cs.target_node, ast.Lambda):
            t = make_trans()
            cb = cs.target_node
            params = [a.arg for a in cb.args.args]
            for pn in params:
                t.locals.add(pn)
            arg_list = ", ".join(["s", "p", *params])
            body_js = f"return {t.emit_expr(cb.body)};"
            self._merge_usage(t)
            fields.append(f"fn: async ({arg_list}) => {{ {body_js} }}")

            default_lazy = bool(params)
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

        return f"{{ {', '.join(fields)} }}"

    def _merge_usage(self, trans: PyToJs) -> None:
        self._used_py.update(trans.used_py)
        self._used_props.update(trans.used_props)
        self._used_fns.update(trans.used_fns)
        self._used_modules.update(trans.used_modules)
        self._referenced_components.update(trans.used_components)
