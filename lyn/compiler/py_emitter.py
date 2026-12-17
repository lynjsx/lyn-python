"""Compiles a FileAnalysis into fast, standalone Python SSR code plus IslandPlans
(which JsEmitter uses to emit matching browser hydration bindings 1:1).
"""

from __future__ import annotations

import ast
import json
import re
import textwrap
from dataclasses import dataclass, field
from typing import Any

from ..errors import CompileError
from .analyzer import CALL_STATE_SLOTS, ComponentDef, FileAnalysis, FunctionDef
from .jsx_ast import (
    VOID_TAGS,
    ComponentNode,
    ElementNode,
    ExprNode,
    FragmentNode,
    TextNode,
)

JSX_PLACEHOLDER_RE = re.compile(r"\(__lyn_jsx__\((\d+)\)\s*\)")
EVENT_ATTR_RE = re.compile(r"^on([A-Z].*)$")
LYN_DECORATORS = frozenset({"route", "auth", "rate_limit", "service"})


_LINE_MARK_RE = re.compile(r"^[ \t]*# lyn:line=(\d+):(\d+)$")


def line_mark(node: ast.AST) -> str:
    """A comment naming the .lynpy lines the code after it comes from: compile_module() gives the compiled code
    those line numbers, so a traceback points at the user's line."""
    line = getattr(node, "lineno", 1)
    return f"# lyn:line={line}:{getattr(node, 'end_lineno', None) or line}"


def compile_module(python_code: str, filename: str) -> Any:
    """Compiles generated Python with each statement on its line in the .lynpy file (see line_mark): line i of the
    generated code after a mark for lines a..b is line a + (i - mark - 1), at most b."""
    lines = python_code.split("\n")
    table: list[int] = []
    base, start, end = 1, None, 1
    for i, text in enumerate(lines, start=1):
        m = _LINE_MARK_RE.match(text)
        if m:
            base, end, start = int(m.group(1)), int(m.group(2)), i + 1
            table.append(base)
            continue
        table.append(base if start is None else min(base + (i - start), max(end, base)))
    tree = ast.parse(python_code, filename=filename)
    for node in ast.walk(tree):
        if not hasattr(node, "lineno") or getattr(node, "lineno", None) is None:
            continue
        lo = table[min(node.lineno, len(table)) - 1]
        end_lineno = getattr(node, "end_lineno", None) or node.lineno
        hi = max(lo, table[min(end_lineno, len(table)) - 1])
        node.lineno, node.end_lineno = lo, hi
        node.col_offset, node.end_col_offset = 0, 0
    return compile(tree, filename, "exec")


def prop_line(component: str, prop: str) -> str:
    """The line that sends a prop to the browser; `keep_used_props` drops it again when no browser code reads it."""
    return f"if __LynCtx.json_safe({prop}): __lyn_props[{prop!r}] = {prop}  # {component}"


def keep_used_props(python_code: str, plans: dict[str, IslandPlan]) -> str:
    """Leaves out of the page every prop an island's browser code never reads: `<UserCard user={user}/>` shows the
    name, and the rest of the row (a password hash, an API token) must not be in the page's source."""
    unused = {
        "    " + prop_line(name, p.name)
        for name, plan in plans.items()
        for p in plan.component.params
        if p.name not in plan.used_props
    }
    return "\n".join(line for line in python_code.split("\n") if line not in unused)


@dataclass
class IslandPlan:
    component: ComponentDef
    events: list[dict[str, Any]] = field(default_factory=list)
    texts: list[dict[str, Any]] = field(default_factory=list)
    attrs: list[dict[str, Any]] = field(default_factory=list)
    blocks: list[dict[str, Any]] = field(default_factory=list)
    used_props: dict[str, bool] = field(default_factory=dict)
    has_root_tag: bool = False


@dataclass
class PyEmitResult:
    python_code: str
    island_plans: dict[str, IslandPlan]


class PyEmitter:
    def __init__(self, analysis: FileAnalysis, module_name: str) -> None:
        self._analysis = analysis
        self._module_name = module_name
        self._jsx_nodes = analysis.jsx_nodes
        self._py_src = analysis.python_source
        self._island_plans: dict[str, IslandPlan] = {}
        self._el_counter = 0
        self._text_counter = 0
        self._block_counter = 0
        self._reactive_names: set[str] = set()

    def emit(self) -> PyEmitResult:
        lines: list[str] = [
            f"# Compiled by lyn-python from {self._analysis.file}",
            "from __future__ import annotations",
            "from lyn.runtime.helpers import *",
            "from lyn.runtime.raw_html import RawHtml as __LynRawHtml",
            "from lyn.runtime.component_context import ComponentContext as __LynCtx",
            "from lyn.runtime.context_store import ContextStore as __LynContextStore",
            "from lyn.runtime.live_hub import LiveHub as __LynLiveHub",
            "from lyn.runtime.handler import NOOP as __LYN_NOOP",
            "",
        ]

        # The module's statements, functions and components in the file's order, as Python runs it: a constant
        # computed by a function defined above it works, as it does in Python (DATA = make() after def make()).
        chunks: list[tuple[int, int, Any]] = []
        for idx, st in enumerate(self._analysis.top_level_stmts):
            chunks.append((st.lineno, idx, st))
        for fn in self._analysis.functions:
            chunks.append((fn.ast_node.lineno, 0, fn))
        for comp in self._analysis.components:
            chunks.append((comp.ast_node.lineno, 0, comp))
        if not self._analysis.top_level_stmts and self._analysis.top_level_code.strip():
            lines.append(self._replace_jsx_in_python(self._analysis.top_level_code.strip(), None))
        for _, _, item in sorted(chunks, key=lambda c: (c[0], c[1])):
            if isinstance(item, ast.stmt):
                lines.append(line_mark(item))
                lines.append(self._replace_jsx_in_python(self._slice(item), None))
            elif isinstance(item, FunctionDef):
                lines.append(self._emit_function(item))
            else:
                lines.append(self._emit_component(item))
            lines.append("")

        return PyEmitResult(python_code="\n".join(lines), island_plans=self._island_plans)

    def _slice(self, node: ast.AST | None) -> str:
        if node is None:
            return ""
        seg = ast.get_source_segment(self._py_src, node)
        if seg is not None:
            col = getattr(node, "col_offset", 0) or 0
            if col > 0 and "\n" in seg:
                return textwrap.dedent((" " * col) + seg)
            return seg
        return ast.unparse(node)

    def _emit_function(self, fn: FunctionDef) -> str:
        parts: list[str] = []
        # Preserve any non-Lyn decorators
        for dec in fn.ast_node.decorator_list:
            dec_name = None
            if isinstance(dec, ast.Name):
                dec_name = dec.id
            elif isinstance(dec, ast.Call) and isinstance(dec.func, ast.Name):
                dec_name = dec.func.id
            if dec_name not in LYN_DECORATORS:
                parts.append(f"@{self._slice(dec)}")

        sig = self._format_params(fn.params)
        ret_ann = f" -> {self._slice(fn.ast_node.returns)}" if fn.ast_node.returns else ""
        parts.append(line_mark(fn.ast_node))
        parts.append(f"def {fn.name}({sig}){ret_ann}:")
        body_lines: list[str] = []
        for stmt in fn.ast_node.body:
            code = self._replace_jsx_in_python(self._slice(stmt), None)
            body_lines.append(textwrap.indent(line_mark(stmt) + "\n" + code, "    "))
        if not body_lines:
            body_lines.append("    pass")
        parts.extend(body_lines)
        return "\n".join(parts)

    def _emit_component(self, comp: ComponentDef) -> str:
        plan: IslandPlan | None = None
        if comp.is_interactive:
            plan = IslandPlan(component=comp)
            self._island_plans[comp.name] = plan
            self._el_counter = 0
            self._text_counter = 0
            self._block_counter = 0
            self._reactive_names = self._build_reactive_set(comp)
        else:
            self._reactive_names = set()

        sig = self._format_params(comp.params)
        has_children = any(p.name == "children" or p.kind == "keyrest" for p in comp.params)
        if has_children:
            full_sig = sig
        elif not sig:
            full_sig = "children=None"
        else:
            has_star = any(p.kind in ("rest", "keyreq", "keyopt") for p in comp.params)
            if has_star:
                full_sig = f"{sig}, children=None"
            else:
                full_sig = f"{sig}, children=None"

        compiled: list[str] = []
        if comp.is_interactive:
            compiled.append("__lyn_island_id = __LynCtx.next_island_id()")
            compiled.append("__lyn_state = {}")
            compiled.append("__lyn_live = {}")
            compiled.append("__lyn_props = {}")
            for p in comp.params:
                if p.kind in ("rest", "keyrest"):
                    continue
                compiled.append(prop_line(comp.name, p.name))

        state_var_names = self._state_var_names(comp)
        for stmt in comp.ast_node.body:
            compiled.append(line_mark(stmt) + "\n" + self._emit_component_stmt(stmt, comp, plan, state_var_names))

        if not compiled:
            compiled.append("return __LynRawHtml('')")

        body_str = "\n".join(textwrap.indent(chunk, "    ") for chunk in compiled if chunk)
        dec_lines: list[str] = []
        for dec in comp.ast_node.decorator_list:
            dec_name = None
            if isinstance(dec, ast.Name):
                dec_name = dec.id
            elif isinstance(dec, ast.Call) and isinstance(dec.func, ast.Name):
                dec_name = dec.func.id
            if dec_name not in LYN_DECORATORS:
                dec_lines.append(f"@{self._slice(dec)}")
        header = ("\n".join(dec_lines) + "\n") if dec_lines else ""
        return f"{header}{line_mark(comp.ast_node)}\ndef {comp.name}({full_sig}):\n{body_str}"

    def _state_var_names(self, comp: ComponentDef) -> set[str]:
        names: set[str] = set()
        for sv in comp.state_vars:
            names.add(sv.name)
        for cv in comp.context_vars:
            names.add(cv.name)
        for lv in comp.live_vars:
            names.add(lv.name)
        for cs in comp.call_specs:
            for slot in CALL_STATE_SLOTS:
                if slot in cs.vars:
                    names.add(cs.vars[slot])
        return names

    def _emit_component_stmt(
        self,
        stmt: ast.stmt,
        comp: ComponentDef,
        plan: IslandPlan | None,
        state_var_names: set[str],
    ) -> str:
        # 1. `data, status, error, loading, run, progress, error_data, code = call(...)`
        if (
            comp.is_interactive
            and isinstance(stmt, ast.Assign)
            and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], (ast.Tuple, ast.List))
            and isinstance(stmt.value, ast.Call)
            and isinstance(stmt.value.func, ast.Name)
            and stmt.value.func.id == "call"
        ):
            spec = next((cs for cs in comp.call_specs if cs.line == stmt.lineno), None)
            if spec is not None:
                init_code = spec.options["initial"]["code"] if "initial" in spec.options else "None"
                lines = [f"__lyn_call_init = ({init_code})"]
                if "data" in spec.vars:
                    v = spec.vars["data"]
                    lines.append(f"{v} = __lyn_call_init")
                    lines.append(f"__lyn_state[{v!r}] = __lyn_call_init")
                if "status" in spec.vars:
                    v = spec.vars["status"]
                    lines.append(f"{v} = 'idle'")
                    lines.append(f"__lyn_state[{v!r}] = 'idle'")
                if "error" in spec.vars:
                    v = spec.vars["error"]
                    lines.append(f"{v} = None")
                    lines.append(f"__lyn_state[{v!r}] = None")
                if "loading" in spec.vars:
                    v = spec.vars["loading"]
                    lines.append(f"{v} = False")
                    lines.append(f"__lyn_state[{v!r}] = False")
                if "run" in spec.vars:
                    v = spec.vars["run"]
                    lines.append(f"{v} = __LYN_NOOP")
                if "progress" in spec.vars:
                    v = spec.vars["progress"]
                    lines.append(f"{v} = 0")
                    lines.append(f"__lyn_state[{v!r}] = 0")
                if "error_data" in spec.vars:
                    v = spec.vars["error_data"]
                    lines.append(f"{v} = None")
                    lines.append(f"__lyn_state[{v!r}] = None")
                # (the HTTP status of the last response: none yet)
                if "code" in spec.vars:
                    v = spec.vars["code"]
                    lines.append(f"{v} = 0")
                    lines.append(f"__lyn_state[{v!r}] = 0")
                return "\n".join(lines)

        # 2. `x = state(...)`, `x = context(...)`, `x = live(...)`
        if (
            comp.is_interactive
            and isinstance(stmt, ast.Assign)
            and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], ast.Name)
            and isinstance(stmt.value, ast.Call)
            and isinstance(stmt.value.func, ast.Name)
        ):
            vname = stmt.targets[0].id
            fname = stmt.value.func.id
            if fname == "state":
                sv = next((s for s in comp.state_vars if s.name == vname), None)
                if sv is not None:
                    return f"{vname} = ({sv.init_code})\n__lyn_state[{vname!r}] = {vname}"
            elif fname == "context":
                cv = next((c for c in comp.context_vars if c.name == vname), None)
                if cv is not None:
                    return (
                        f"{vname} = __LynContextStore.read({cv.key_code}, {cv.default_code})\n"
                        f"__lyn_state[{vname!r}] = {vname}"
                    )
            elif fname == "live":
                lv = next((l for l in comp.live_vars if l.name == vname), None)
                if lv is not None:
                    rpc_name, rpc_args = self._extract_live_rpc(lv.init_code)
                    if lv.channel_code is not None:
                        return "\n".join(
                            [
                                f"{vname} = ({lv.init_code})",
                                f"__lyn_state[{vname!r}] = {vname}",
                                f"__lyn_live[{vname!r}] = __LynLiveHub.subscription_meta({lv.channel_code}, rpc={rpc_name!r}, args={rpc_args})",
                            ]
                        )
                    return "\n".join(
                        [
                            f"{vname}, __lyn_auto_ch = __LynLiveHub.track_channels(lambda: ({lv.init_code}))",
                            f"__lyn_state[{vname!r}] = {vname}",
                            f"__lyn_live[{vname!r}] = __LynLiveHub.subscription_meta(__lyn_auto_ch, rpc={rpc_name!r}, args={rpc_args})",
                        ]
                    )

        # 3. Nested `def handler(...): ...` — inject `nonlocal` for mutated state vars so Python is always valid
        if comp.is_interactive and isinstance(stmt, ast.FunctionDef):
            mutated = self._find_mutated_vars(stmt, state_var_names)
            src = self._replace_jsx_in_python(self._slice(stmt), None)
            if mutated:
                header, sep, rest = src.partition("\n")
                nonlocal_stmt = f"    nonlocal {', '.join(sorted(mutated))}"
                return f"{header}\n{nonlocal_stmt}\n{rest}" if sep else src
            return src

        # 4. `return <jsx>`
        if isinstance(stmt, ast.Return):
            if stmt.value is not None:
                rendered = self._compile_python_expr_with_jsx(stmt.value, comp, plan, is_root=True)
                return self._wrap_island_return(rendered, comp, plan)
            return "return __LynRawHtml('')"

        # 5. `if/elif/else` containing `return <jsx>`
        if isinstance(stmt, ast.If) and self._contains_return(stmt):
            return self._emit_if_with_returns(stmt, comp, plan, state_var_names)

        # 6. Regular statement (may contain inline JSX in a variable)
        return self._replace_jsx_in_python(self._slice(stmt), plan, is_root=False)

    def _emit_if_with_returns(
        self,
        if_node: ast.If,
        comp: ComponentDef,
        plan: IslandPlan | None,
        state_var_names: set[str],
    ) -> str:
        lines: list[str] = [f"if {self._replace_jsx_in_python(self._slice(if_node.test), None)}:"]
        for s in if_node.body:
            lines.append(textwrap.indent(line_mark(s) + "\n" + self._emit_component_stmt(s, comp, plan, state_var_names), "    "))
        if if_node.orelse:
            if len(if_node.orelse) == 1 and isinstance(if_node.orelse[0], ast.If):
                nested = self._emit_if_with_returns(if_node.orelse[0], comp, plan, state_var_names)
                lines.append("el" + nested)
            else:
                lines.append("else:")
                for s in if_node.orelse:
                    lines.append(textwrap.indent(line_mark(s) + "\n" + self._emit_component_stmt(s, comp, plan, state_var_names), "    "))
        return "\n".join(lines)

    def _contains_return(self, node: ast.AST) -> bool:
        for child in ast.walk(node):
            if isinstance(child, ast.Return):
                return True
        return False

    def _find_mutated_vars(self, fn_node: ast.FunctionDef, state_vars: set[str]) -> set[str]:
        if not state_vars:
            return set()
        param_names = {a.arg for a in fn_node.args.args} | {a.arg for a in fn_node.args.kwonlyargs}
        if fn_node.args.vararg:
            param_names.add(fn_node.args.vararg.arg)
        if fn_node.args.kwarg:
            param_names.add(fn_node.args.kwarg.arg)
        mutated: set[str] = set()
        for n in ast.walk(fn_node):
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
                if n.id in state_vars and n.id not in param_names:
                    mutated.add(n.id)
        return mutated

    def _wrap_island_return(self, rendered_expr: str, comp: ComponentDef, plan: IslandPlan | None) -> str:
        if comp.is_interactive and plan is not None:
            return "\n".join(
                [
                    f"__lyn_html = ({rendered_expr})",
                    "__LynCtx.record_island(",
                    "    id=__lyn_island_id,",
                    f"    component={comp.name!r},",
                    f"    file={self._analysis.file!r},",
                    "    state=__lyn_state,",
                    "    props=__lyn_props,",
                    "    live=__lyn_live,",
                    ")",
                    "return __LynCtx.wrap_island(",
                    "    __lyn_html,",
                    "    id=__lyn_island_id,",
                    f"    component={comp.name!r},",
                    "    state=__lyn_state,",
                    "    props=__lyn_props,",
                    "    live=__lyn_live,",
                    f"    has_root_tag={plan.has_root_tag!r},",
                    ")",
                ]
            )
        return f"return __LynRawHtml.wrap({rendered_expr})"

    def _compile_python_expr_with_jsx(
        self, node: ast.expr, comp: ComponentDef, plan: IslandPlan | None, is_root: bool = False
    ) -> str:
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "__lyn_jsx__"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, int)
        ):
            return self._emit_jsx_python(self._jsx_nodes[node.args[0].value], plan, is_root=is_root)
        return self._replace_jsx_in_python(self._slice(node), plan, is_root=is_root)

    def _replace_jsx_in_python(self, code: str, plan: IslandPlan | None, is_root: bool = False) -> str:
        def repl(match: re.Match[str]) -> str:
            jid = int(match.group(1))
            return f"({self._emit_jsx_python(self._jsx_nodes[jid], plan, is_root=is_root)})"

        return JSX_PLACEHOLDER_RE.sub(repl, code)

    def _emit_jsx_python(self, jnode: Any, plan: IslandPlan | None, is_root: bool = False) -> str:
        if isinstance(jnode, TextNode):
            return f"__LynRawHtml({json.dumps(self._escape_static_text(jnode.text))})"
        if isinstance(jnode, ExprNode):
            return self._emit_jsx_expr_python(jnode, plan)
        if isinstance(jnode, FragmentNode):
            parts = [self._emit_jsx_python(c, plan, is_root=False) for c in jnode.children]
            return f"__LynRawHtml.join([{', '.join(parts)}])"
        if isinstance(jnode, ComponentNode):
            return self._emit_component_tag_python(jnode, plan)
        if isinstance(jnode, ElementNode):
            return self._emit_element_python(jnode, plan, is_root=is_root)
        return "__LynRawHtml('')"

    def _emit_element_python(self, el: ElementNode, plan: IslandPlan | None, is_root: bool = False) -> str:
        tag = el.tag
        is_void = tag.lower() in VOID_TAGS
        el_id: int | None = None
        attr_parts: list[str] = []
        raw_html_expr: str | None = None
        textarea_value: str | None = None
        perm_cond: str | None = None

        for attr in el.attrs:
            if attr.name == "permission":
                if attr.kind == "string":
                    perm_cond = f"is_allowed({attr.value!r})"
                elif attr.kind == "expr":
                    perm_val = self._replace_jsx_in_python(attr.value, None)
                    perm_cond = f"is_allowed(str({perm_val}))"
                break

        if is_root and plan is not None and perm_cond is None:
            plan.has_root_tag = True
            attr_parts.append(
                f"' data-pe-id=\"' + __lyn_island_id + '\" data-pe-comp=\"' + {plan.component.name!r} + '\"'"
            )

        for attr in el.attrs:
            if attr.name == "permission":
                continue

            em = EVENT_ATTR_RE.match(attr.name)
            if em:
                if plan is None:
                    continue
                if el_id is None:
                    el_id = self._next_el_id()
                ev_name = self._normalize_event_name(em.group(1))
                plan.events.append({"el": el_id, "event": ev_name, "code": attr.value, "line": attr.line})
                continue

            if attr.name == "html":
                if plan is not None and self._expr_reactive(attr.value):
                    if el_id is None:
                        el_id = self._next_el_id()
                    plan.attrs.append({"el": el_id, "attr": "html", "code": attr.value, "line": attr.line})
                attr_parts.append(json.dumps(' data-pe-html=""'))
                raw_html_expr = (
                    json.dumps(attr.value)
                    if attr.kind == "string"
                    else f"({self._replace_jsx_in_python(attr.value, None)})"
                )
                continue

            if attr.name == "key":
                continue

            if attr.kind == "expr" and attr.name.lower().startswith("on"):
                # `onclick={x}` isn't an event binding (that's `onClick`): it would put the value in the page as
                # script to run.
                raise CompileError(
                    f"<{tag} {attr.name}={{...}}>: lowercase on* attributes run their value as script; "
                    f"use on{attr.name[2:3].upper()}{attr.name[3:]}={{handler}}",
                    self._analysis.file,
                    attr.line,
                    attr.col,
                )

            html_name = "class" if attr.name == "className" else ("for" if attr.name == "htmlFor" else attr.name)

            if tag.lower() == "textarea" and attr.name == "value":
                # A textarea has no value attribute: the server writes the value as its content
                if attr.kind == "expr":
                    if plan is not None and self._expr_reactive(attr.value):
                        if el_id is None:
                            el_id = self._next_el_id()
                        plan.attrs.append({"el": el_id, "attr": "value", "code": attr.value, "line": attr.line})
                    textarea_value = f"({self._replace_jsx_in_python(attr.value, None)})"
                else:
                    textarea_value = json.dumps(attr.value if attr.kind == "string" else "")
                continue

            if attr.kind == "bool":
                attr_parts.append(json.dumps(f" {html_name}"))
            elif attr.kind == "string":
                attr_parts.append(f"__LynRawHtml.attr({html_name!r}, {json.dumps(attr.value)})")
            elif attr.kind == "expr":
                if plan is not None and self._expr_reactive(attr.value):
                    if el_id is None:
                        el_id = self._next_el_id()
                    plan.attrs.append({"el": el_id, "attr": attr.name, "code": attr.value, "line": attr.line})
                py_val = self._replace_jsx_in_python(attr.value, None)
                attr_parts.append(f"__LynRawHtml.attr({html_name!r}, ({py_val}))")

        if el_id is not None:
            attr_parts.append(json.dumps(f' data-pe-e="{el_id}"'))

        open_chunks = [json.dumps(f"<{tag}")] + [f"({ap})" for ap in attr_parts] + ['">"']
        open_tag = " + ".join(open_chunks)

        if is_void:
            rendered = f"__LynRawHtml({open_tag})"
        elif textarea_value is not None:
            rendered = f"__LynRawHtml({open_tag} + __LynRawHtml.textarea_value({textarea_value}) + {json.dumps(f'</{tag}>')})"
        elif raw_html_expr is not None:
            rendered = f"__LynRawHtml({open_tag} + __LynRawHtml.inner_html({raw_html_expr}) + {json.dumps(f'</{tag}>')})"
        else:
            child_exprs = [self._emit_jsx_python(c, plan, is_root=False) for c in el.children]
            if not child_exprs:
                rendered = f"__LynRawHtml({open_tag} + {json.dumps(f'</{tag}>')})"
            else:
                rendered = (
                    f"__LynRawHtml({open_tag} + str(__LynRawHtml.join([{', '.join(child_exprs)}]))"
                    f" + {json.dumps(f'</{tag}>')})"
                )

        if perm_cond is not None:
            return f"({rendered} if {perm_cond} else __LynRawHtml(''))"
        return rendered

    def _emit_jsx_expr_python(self, expr_node: ExprNode, plan: IslandPlan | None) -> str:
        code = expr_node.code
        has_jsx = "__lyn_jsx__(" in code
        reactive = plan is not None and self._expr_reactive(code)

        if reactive and has_jsx:
            slot = self._next_block_id()
            plan.blocks.append({"slot": slot, "code": code, "line": expr_node.line})  # type: ignore[union-attr]
            plan.component.uses_blocks = True  # type: ignore[union-attr]
            ssr_expr = self._replace_jsx_in_python(code, None)
            return (
                f"__LynRawHtml('<!--pe:b:{slot}-->' + __LynRawHtml.render_value({ssr_expr}) + '<!--/pe:b:{slot}-->')"
            )
        if reactive:
            slot = self._next_text_id()
            plan.texts.append({"slot": slot, "code": code, "line": expr_node.line})  # type: ignore[union-attr]
            ssr_expr = self._replace_jsx_in_python(code, None)
            # The closing marker keeps static text after the value out of the value's text node.
            return f"__LynRawHtml('<!--pe:t:{slot}-->' + __LynRawHtml.render_value({ssr_expr}) + '<!--/pe:t:{slot}-->')"

        ssr_expr = self._replace_jsx_in_python(code, None)
        return f"__LynRawHtml(__LynRawHtml.render_value({ssr_expr}))"

    def _emit_component_tag_python(self, comp_node: ComponentNode, plan: IslandPlan | None) -> str:
        reactive_props = plan is not None and any(a.kind == "expr" and self._expr_reactive(a.value) for a in comp_node.attrs)
        call_py = self._build_component_call_python(comp_node)

        if reactive_props and plan is not None:
            slot = self._next_block_id()
            j_id = len(self._jsx_nodes)
            self._jsx_nodes.append(comp_node)
            plan.blocks.append({"slot": slot, "code": f"__lyn_jsx__({j_id})", "line": comp_node.line})
            plan.component.uses_blocks = True
            return f"__LynRawHtml('<!--pe:b:{slot}-->' + str({call_py}) + '<!--/pe:b:{slot}-->')"
        return call_py

    def _build_component_call_python(self, comp_node: ComponentNode) -> str:
        items: list[str] = []
        perm_arg: str | None = None
        for a in comp_node.attrs:
            if a.name == "key":
                continue
            if a.name == "permission":
                if a.kind == "string":
                    perm_arg = json.dumps(a.value)
                elif a.kind == "expr":
                    perm_arg = f"({self._replace_jsx_in_python(a.value, None)})"
                continue
            if a.kind == "string":
                val_py = json.dumps(a.value)
            elif a.kind == "bool":
                val_py = "True"
            else:
                val_py = f"({self._replace_jsx_in_python(a.value, None)})"
            items.append(f"{a.name!r}: {val_py}")

        if comp_node.children:
            kids = [self._emit_jsx_python(c, None, is_root=False) for c in comp_node.children]
            items.append(f"'children': __LynRawHtml.join([{', '.join(kids)}])")

        perm_kw = f", permission={perm_arg}" if perm_arg is not None else ""
        return f"__LynCtx.call_component({comp_node.name!r}, globals(), {{{', '.join(items)}}}{perm_kw})"

    def _build_reactive_set(self, comp: ComponentDef) -> set[str]:
        rset: set[str] = set()
        for sv in comp.state_vars:
            rset.add(sv.name)
        for cv in comp.context_vars:
            rset.add(cv.name)
        for lv in comp.live_vars:
            rset.add(lv.name)
        for cs in comp.call_specs:
            for v in cs.vars.values():
                rset.add(v)
        for dv in comp.derived_vars:
            rset.add(dv.name)
        return rset

    def _expr_reactive(self, code: str) -> bool:
        if not self._reactive_names and "Page.path" not in code and "__lyn_jsx__(" not in code:
            return False
        if "Page.path" in code:
            return True
        try:
            tree = ast.parse(code, mode="eval")
        except SyntaxError:
            return False

        for n in ast.walk(tree):
            if (
                isinstance(n, ast.Call)
                and isinstance(n.func, ast.Name)
                and n.func.id == "__lyn_jsx__"
                and n.args
                and isinstance(n.args[0], ast.Constant)
                and isinstance(n.args[0].value, int)
            ):
                if self._jsx_reactive_or_interactive(self._jsx_nodes[n.args[0].value]):
                    return True
            elif isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load) and n.id in self._reactive_names:
                return True
        return False

    def _jsx_reactive_or_interactive(self, jnode: Any) -> bool:
        if isinstance(jnode, (ElementNode, ComponentNode)):
            for attr in jnode.attrs:
                if EVENT_ATTR_RE.match(attr.name) or (attr.kind == "expr" and self._expr_reactive(attr.value)):
                    return True
            return any(self._jsx_reactive_or_interactive(c) for c in jnode.children)
        if isinstance(jnode, FragmentNode):
            return any(self._jsx_reactive_or_interactive(c) for c in jnode.children)
        if isinstance(jnode, ExprNode):
            return self._expr_reactive(jnode.code)
        return False

    def _extract_live_rpc(self, init_code: str) -> tuple[str | None, str]:
        try:
            tree = ast.parse(init_code, mode="eval")
            body = tree.body
            if isinstance(body, ast.Call) and isinstance(body.func, ast.Name):
                args = [ast.unparse(a) for a in body.args]
                return body.func.id, f"[{', '.join(args)}]"
        except SyntaxError:
            pass
        return None, "[]"

    def _normalize_event_name(self, raw: str) -> str:
        lower = raw.lower()
        return "dblclick" if lower == "doubleclick" else lower

    def _next_el_id(self) -> int:
        val = self._el_counter
        self._el_counter += 1
        return val

    def _next_text_id(self) -> int:
        val = self._text_counter
        self._text_counter += 1
        return val

    def _next_block_id(self) -> int:
        val = self._block_counter
        self._block_counter += 1
        return val

    def _format_params(self, params: list[Any]) -> str:
        parts: list[str] = []
        kwonly_started = False
        has_rest = False
        for p in params:
            ann = f": {p.annotation}" if p.annotation else ""
            if p.kind == "req":
                parts.append(f"{p.name}{ann}")
            elif p.kind == "opt":
                parts.append(f"{p.name}{ann}={p.default_code}")
            elif p.kind == "rest":
                has_rest = True
                parts.append(f"*{p.name}")
            elif p.kind == "keyreq":
                if not kwonly_started and not has_rest:
                    parts.append("*")
                    kwonly_started = True
                parts.append(f"{p.name}{ann}")
            elif p.kind == "keyopt":
                if not kwonly_started and not has_rest:
                    parts.append("*")
                    kwonly_started = True
                parts.append(f"{p.name}{ann}={p.default_code}")
            elif p.kind == "keyrest":
                parts.append(f"**{p.name}")
        return ", ".join(parts)

    def _escape_static_text(self, s: str) -> str:
        return re.sub(r"&(?!#?[A-Za-z0-9]+;)", "&amp;", s).replace("<", "&lt;").replace(">", "&gt;")
