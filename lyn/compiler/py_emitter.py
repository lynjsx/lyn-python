"""Compiles a FileAnalysis into fast, standalone Python SSR code plus IslandPlans
(which JsEmitter uses to emit matching browser hydration bindings 1:1).
"""

from __future__ import annotations

import ast
import io
import json
import re
import tokenize
from dataclasses import dataclass, field
from typing import Any

from ..errors import CompileError
from .analyzer import CALL_STATE_SLOTS, ComponentDef, FileAnalysis, FunctionDef
from .flow import Formula, f_and, f_lit, f_lits, f_or, f_ways, has_return, in_scope
from .jsx_ast import (
    VOID_TAGS,
    ComponentNode,
    ElementNode,
    ExprNode,
    FragmentNode,
    TextNode,
    parse_expression,
)

# The end of a line inside a statement, until lay_out(): it belongs to an expression in brackets or to a text, so that the
# lines after it are never indented
_NL = "\ufdd0"
# The line of the .lynpy file that what follows is on, in brackets: lay_out() puts it there
_AT = "\ufdd1"
_PLACE_RE = re.compile(f"({_NL}|{_AT}\\d+{_AT})")

JSX_PLACEHOLDER_RE = re.compile(rf"\(__lyn_jsx__\((\d+)\)([\s{_NL}]*)\)")
EVENT_ATTR_RE = re.compile(r"^on([A-Z].*)$")
LYN_DECORATORS = frozenset({"route", "auth", "rate_limit", "service"})


_LINE_MARK_RE = re.compile(r"^[ \t]*# lyn:line=(\d+):(\d+)$")


def line_mark(node: ast.AST) -> str:
    """A comment naming the .lynpy lines the code after it comes from: compile_module() gives the compiled code
    those line numbers, so a traceback points at the user's line."""
    line = getattr(node, "lineno", 1)
    return f"# lyn:line={line}:{getattr(node, 'end_lineno', None) or line}"


def line_table(python_code: str) -> list[tuple[int, tuple[int, int] | None]]:
    """For each line of the generated code: the .lynpy line it comes from (see compile_module), and the lines a..b
    of the mark it is under, or None before the first mark (the imports every compiled file starts with)."""
    table: list[tuple[int, tuple[int, int] | None]] = []
    base, start, end = 1, None, 1
    for i, text in enumerate(python_code.split("\n"), start=1):
        m = _LINE_MARK_RE.match(text)
        if m:
            base, end, start = int(m.group(1)), int(m.group(2)), i + 1
            table.append((base, (base, max(end, base))))
            continue
        if start is None:
            table.append((base, None))
        else:
            table.append((min(base + (i - start), max(end, base)), (base, max(end, base))))
    return table


def lay_out(code: str) -> str:
    """Generated code with the ends of lines inside its statements, and every expression of the markup on its own line of the
    .lynpy file: a traceback names that line, and not the first one of the statement."""
    out: list[str] = []
    current = 1
    for text in code.split("\n"):
        mark = _LINE_MARK_RE.match(text)
        if mark:
            current = int(mark.group(1))
            out.append(text)
            continue
        if _NL in text or _AT in text:
            pieces = _PLACE_RE.split(text)
            for i in range(1, len(pieces), 2):
                wanted = current + 1 if pieces[i] == _NL else int(pieces[i][1:-1])
                pieces[i] = "\n" * max(0, wanted - current)
                current = max(current, wanted)
            text = "".join(pieces)
        out.append(text)
        current += 1
    return "\n".join(out)


def _inside(code: str) -> str:
    """The code of an expression, whose lines all belong to one statement."""
    return code.replace("\n", _NL)


def _place(line: int) -> str:
    return f"{_AT}{line}{_AT}"


def _indented(code: str, by: str = "    ") -> str:
    return "\n".join(by + line if line.strip() else line for line in code.split("\n"))


def _continued_lines(source: str) -> set[int]:
    """The lines that go on with a statement begun on a line before: inside brackets or a text, or after a backslash."""
    found: set[int] = set()
    start: int | None = None
    try:
        for token in tokenize.generate_tokens(io.StringIO(source).readline):
            if token.type == tokenize.NEWLINE:
                if start is not None:
                    found.update(range(start + 1, token.start[0] + 1))
                start = None
            elif start is None and token.type not in (tokenize.NL, tokenize.COMMENT, tokenize.INDENT, tokenize.DEDENT):
                start = token.start[0]
    except (tokenize.TokenError, SyntaxError):
        pass
    return found


def compile_module(python_code: str, filename: str) -> Any:
    """Compiles generated Python with each statement on its line in the .lynpy file (see line_mark): line i of the
    generated code after a mark for lines a..b is line a + (i - mark - 1), at most b."""
    table = [line for line, _ in line_table(python_code)]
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
    """The line that sends a prop to the browser."""
    return f"if __LynCtx.json_safe({prop}): __lyn_props[{prop!r}] = {prop}  # {component}"


# Lines finish_component() fills in or drops, once the browser code is compiled and says what it reads
_SETUP_MARK = "# lyn:setup"
_SEND_MARK = "# lyn:send"
_REACHED_MARK = "# lyn:reached="
_LOCAL_MARK = "# lyn:local="
_TEST_RE = re.compile(r"__LYN_TEST_(\d+)__")


def _py_formula(f: Formula) -> str:
    if isinstance(f, bool):
        return repr(f)
    ways = [" and ".join(f"__lyn_decided({k}) is {v}" for k, v in way) for way in f_ways(f)]
    return f"({' or '.join(ways)})"


def _sure(f: Formula, flow: Any) -> Formula:
    """A formula without the answers the server can't be sure of: then what it guards is sent whatever they are."""
    if isinstance(f, bool):
        return f
    out: Formula = False
    for way in f_ways(f):
        one: Formula = True
        for k, wanted in way:
            if not flow.unsure(flow.decisions[k]):
                one = f_and(one, f_lit(k, wanted))
        out = f_or(out, one)
    return out


def finish_component(code: str, plan: IslandPlan) -> str:
    """Puts into a component's server code what its browser code needs of the page, and no more: `<UserCard
    user={user}/>` shows the name, and the rest of the row (a password hash, an API token) must not be in the page's
    source. What only a branch the server ruled out reads (after `if not is_admin: return ...`) is left out when it
    did, and so is state. The server's decisions (compiler/flow.py) are made once, where the `if` is or, when state
    kept the component from coming there, before the island is written."""
    flow = plan.component.flow
    assert flow is not None
    prunable = {sv.name for sv in plan.component.state_vars} | {lv.name for lv in plan.component.live_vars}
    prunable |= {cs.vars["data"] for cs in plan.component.call_specs if "data" in cs.vars}

    uses = {what: _sure(guard, flow) for what, guard in plan.uses.items()}
    setup: list[str] = []
    send: list[str] = []
    raw: list[str] = []
    asked: set[int] = set()
    for p in plan.component.params:
        guard = uses.get(("prop", p.name), False)
        if guard is True:
            setup.append(prop_line(plan.component.name, p.name))
        elif guard is not False:
            raw.append(f"{p.name!r}: {p.name}")
            value = f"__lyn_given[{p.name!r}]"
            send.append(f"if {_py_formula(guard)} and __LynCtx.json_safe({value}): __lyn_props[{p.name!r}] = {value}")
            asked |= f_lits(guard)
    for (kind, name), guard in uses.items():
        if kind == "state" and name in prunable and not isinstance(guard, bool):
            send.append(f"if not {_py_formula(guard)}: __lyn_state.pop({name!r}, None); __lyn_live.pop({name!r}, None)")
            asked |= f_lits(guard)
    for (kind, k), guard in sorted(((u, g) for u, g in uses.items() if u[0] == "if"), key=lambda x: x[0][1]):
        if guard is False:
            continue
        test = "" if guard is True else f"{_py_formula(guard)} and "
        send.append(f"if {test}__lyn_decided({k}) is not None: __lyn_props['$if{k}'] = __lyn_decided({k})")
        asked |= {k} | f_lits(guard)

    if asked:
        if raw:
            # (as given: the body may assign them)
            setup.append(f"__lyn_given = {{{', '.join(raw)}}}")
        setup.append("__lyn_ifs = {}")
        outer = sorted(
            {n.target.id for k in asked for n in in_scope(flow.decisions[k].expr or ast.Pass()) if isinstance(n, ast.NamedExpr)}
        )
        if outer:  # (an if's := assigns the component's local: make it one)
            setup.append("if False: " + " = ".join(outer) + " = None")
        setup.append("def __lyn_if(__lyn_k):")
        if outer:
            setup.append(f"    nonlocal {', '.join(outer)}")
        setup.append("    if __lyn_k in __lyn_ifs: return __lyn_ifs[__lyn_k]")
        for k in sorted(asked):
            if flow.decisions[k].expr is not None:
                # (one inside an expression has no if that knows its source)
                source = plan.decisions.get(k) or ast.unparse(flow.decisions[k].expr)  # type: ignore[arg-type]
                setup.append(f"    if __lyn_k == {k}:")
                setup.append("        " + line_mark(flow.decisions[k].expr))
                setup.append(f"        __lyn_ifs[{k}] = True if ({source}) else False")
        setup.append("    return __lyn_ifs.get(__lyn_k, False)")
        # An if the server didn't come to may read what isn't there (user["role"] of nobody): no answer is sent
        setup.append("def __lyn_decided(__lyn_k):")
        setup.append("    try: return __lyn_if(__lyn_k)")
        setup.append("    except Exception: return __lyn_ifs.setdefault(__lyn_k, None)")
        setup.append("def __lyn_send():")
        setup.extend("    " + line for line in send)

    out: list[str] = []
    for line in code.split("\n"):
        bare = line.lstrip()
        indent = line[: len(line) - len(bare)]
        if bare == _SETUP_MARK:
            out.extend(indent + x for x in "\n".join(setup).split("\n") if setup)
        elif bare == _SEND_MARK:
            if asked:
                out.append(indent + "__lyn_send()")
        elif bare.startswith(_REACHED_MARK):
            k = int(bare[len(_REACHED_MARK) :])
            if k in asked:
                out.append(f"{indent}__lyn_ifs[{k}] = True")
        elif bare.startswith(_LOCAL_MARK):
            # (its own decisions, made with the locals it is computed from: they may be assigned again)
            made = flow.made_at.get(plan.locals[int(bare[len(_LOCAL_MARK) :])], [])
            out.extend(f"{indent}__lyn_decided({d.id})" for d in made if d.id in asked)
        else:
            out.append(line)

    def test(m: re.Match[str]) -> str:
        plain, decided, ids = plan.tests[int(m.group(1))]
        return decided if ids & asked else plain

    return _TEST_RE.sub(test, "\n".join(out))


@dataclass
class IslandPlan:
    component: ComponentDef
    events: list[dict[str, Any]] = field(default_factory=list)
    texts: list[dict[str, Any]] = field(default_factory=list)
    attrs: list[dict[str, Any]] = field(default_factory=list)
    blocks: list[dict[str, Any]] = field(default_factory=list)
    used_props: dict[str, bool] = field(default_factory=dict)
    has_root_tag: bool = False
    # What the compiled browser code needs of the page: ("prop" | "state" | "if", name) -> under which decisions
    uses: dict[tuple[str, Any], Formula] = field(default_factory=dict)
    # The conditions of the component's ifs, for finish_component(): (source, with the server's decisions, their ids)
    tests: list[tuple[str, str, set[int]]] = field(default_factory=list)
    decisions: dict[int, str] = field(default_factory=dict)
    root_slot: int | None = None
    locals: list[int] = field(default_factory=list)  # the id() of each statement that gives a local its value


@dataclass
class PyEmitResult:
    python_code: str
    island_plans: dict[str, IslandPlan]
    # The module's parts, in order: code, or the name of an interactive component and its code
    parts: list[tuple[str | None, str]] = field(default_factory=list)

    def finish(self) -> str:
        """The module, once the browser code is compiled (see finish_component)."""
        return lay_out("\n".join(code if name is None else finish_component(code, self.island_plans[name]) for name, code in self.parts))


class PyEmitter:
    def __init__(self, analysis: FileAnalysis, module_name: str) -> None:
        self._analysis = analysis
        self._module_name = module_name
        self._jsx_nodes = analysis.jsx_nodes
        self._py_src = analysis.python_source
        self._continued = _continued_lines(self._py_src)
        self._island_plans: dict[str, IslandPlan] = {}
        self._el_counter = 0
        self._text_counter = 0
        self._block_counter = 0
        self._reactive_names: set[str] = set()
        # Where in the component the markup being written is (see compiler/flow.py)
        self._flow: Any = None
        self._env: dict[str, Any] | None = None
        self._binding: dict[str, Any] = {}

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
        parts: list[tuple[str | None, str]] = [(None, line) for line in lines]
        for _, _, item in sorted(chunks, key=lambda c: (c[0], c[1])):
            if isinstance(item, ast.stmt):
                parts.append((None, line_mark(item)))
                parts.append((None, self._replace_jsx_in_python(self._slice(item), None)))
            elif isinstance(item, FunctionDef):
                parts.append((None, self._emit_function(item)))
            else:
                parts.append((item.name if item.is_interactive else None, self._emit_component(item)))
            parts.append((None, ""))

        return PyEmitResult(lay_out("\n".join(code for _, code in parts)), self._island_plans, parts)

    def _slice(self, node: ast.AST | None) -> str:
        if node is None:
            return ""
        seg = ast.get_source_segment(self._py_src, node)
        if seg is not None:
            first, *rest = seg.split("\n")
            line, col = getattr(node, "lineno", 1), getattr(node, "col_offset", 0) or 0
            for i, text in enumerate(rest, start=1):
                if line + i in self._continued:
                    first += _NL + text
                else:
                    first += "\n" + (text[col:] if not text[:col].strip() else text.lstrip())
            return first
        # (made by the compiler, so without a source of its own)
        return re.sub(r"__lyn_jsx__\(\d+\)", lambda m: f"({m.group(0)})", ast.unparse(node))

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
                parts.append(line_mark(dec))  # (an error in a decorator is at its line)
                parts.append(f"@{self._slice(dec)}")

        sig = self._format_params(fn.params)
        ret_ann = f" -> {self._slice(fn.ast_node.returns)}" if fn.ast_node.returns else ""
        parts.append(line_mark(fn.ast_node))
        parts.append(f"def {fn.name}({sig}){ret_ann}:")
        body_lines: list[str] = []
        for stmt in fn.ast_node.body:
            code = self._replace_jsx_in_python(self._slice(stmt), None)
            body_lines.append(_indented(line_mark(stmt) + "\n" + code))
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
            self._flow = comp.flow
        else:
            self._reactive_names = set()
            self._flow = None
        self._env = None
        self._binding = {}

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
            if comp.live_vars:
                compiled.append("__LynLiveHub.page_cursor()")  # before anything it shows is read
            compiled.append(_SETUP_MARK)

        state_var_names = self._state_var_names(comp)
        for stmt in comp.ast_node.body:
            compiled.append(line_mark(stmt) + "\n" + self._emit_component_stmt(stmt, comp, plan, state_var_names))
        if plan is not None and self._flow is not None and self._flow.root is not None and self._flow.falls_through:
            compiled.append(self._emit_return(None, comp, plan))

        if not compiled:
            compiled.append("return __LynRawHtml('')")

        body_str = "\n".join(_indented(chunk) for chunk in compiled if chunk)
        dec_lines: list[str] = []
        for dec in comp.ast_node.decorator_list:
            dec_name = None
            if isinstance(dec, ast.Name):
                dec_name = dec.id
            elif isinstance(dec, ast.Call) and isinstance(dec.func, ast.Name):
                dec_name = dec.func.id
            if dec_name not in LYN_DECORATORS:
                dec_lines.append(line_mark(dec))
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
                init_code = _inside(spec.options["initial"]["code"]) if "initial" in spec.options else "None"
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
                    return f"{vname} = ({_inside(sv.init_code)})\n__lyn_state[{vname!r}] = {vname}"
            elif fname == "context":
                cv = next((c for c in comp.context_vars if c.name == vname), None)
                if cv is not None:
                    return (
                        f"{vname} = __LynContextStore.read({_inside(cv.key_code)}, {_inside(cv.default_code)})\n"
                        f"__lyn_state[{vname!r}] = {vname}"
                    )
            elif fname == "live":
                lv = next((l for l in comp.live_vars if l.name == vname), None)
                if lv is not None:
                    rpc_name, rpc_args = self._extract_live_rpc(lv.init_code)
                    if lv.channel_code is not None:
                        return "\n".join(
                            [
                                f"{vname} = ({_inside(lv.init_code)})",
                                f"__lyn_state[{vname!r}] = {vname}",
                                f"__lyn_live[{vname!r}] = __LynLiveHub.subscription_meta({_inside(lv.channel_code)}, rpc={rpc_name!r}, args={rpc_args})",
                            ]
                        )
                    return "\n".join(
                        [
                            f"{vname}, __lyn_auto_ch = __LynLiveHub.track_channels(lambda: ({_inside(lv.init_code)}))",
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
                body_line = stmt.lineno + header.count(_NL) + 1
                mark = f"    # lyn:line={body_line}:{max(body_line, stmt.end_lineno or 0)}"
                return f"{header}\n{nonlocal_stmt}\n{mark}\n{rest}" if sep else src
            return src

        # 4. `return <jsx>`
        if isinstance(stmt, ast.Return):
            return self._emit_return(stmt, comp, plan)

        # 5. if/elif/else
        if isinstance(stmt, ast.If) and (self._flow is not None or self._contains_return(stmt)):
            return self._emit_if(stmt, comp, plan, state_var_names)

        # 5b. a loop, with, try or match that returns
        if self._flow is not None and not isinstance(stmt, ast.FunctionDef) and has_return(stmt):
            return self._emit_compound(stmt, comp, plan, state_var_names)

        # 6. Regular statement (may contain inline JSX in a variable)
        mark = ""
        if self._flow is not None:
            self._enter(stmt)
            self._binding["handler_env"] = self._flow.final
            self._binding["guard"] = self._flow.shown_when(stmt)
            if plan is not None and isinstance(stmt, (ast.Assign, ast.Expr)):
                plan.locals.append(id(stmt))
                mark = f"{_LOCAL_MARK}{len(plan.locals) - 1}\n{line_mark(stmt)}\n"
            if id(stmt) in self._flow.promoted:
                plan = None  # the browser renders this markup itself
        return mark + self._replace_jsx_in_python(self._slice(stmt), plan, is_root=False)

    def _enter(self, stmt: ast.AST) -> None:
        """Bindings made from here on are those of markup in stmt."""
        self._env = self._flow.env_at(stmt)
        self._binding = {"env": self._env, "handler_env": self._env, "guard": self._flow.guard_at(stmt)}

    def _emit_return(self, stmt: ast.Return | None, comp: ComponentDef, plan: IslandPlan | None) -> str:
        """A return, or (None) the end of a component whose returns depend on state."""
        value = stmt.value if stmt is not None else None
        flow = self._flow
        if plan is None or flow is None:
            if value is None:
                return "return __LynRawHtml('')"
            return self._wrap_island_return(self._compile_python_expr_with_jsx(value, comp, plan, is_root=True), comp, plan)
        plan.has_root_tag = False
        if flow.root is not None and id(stmt) not in flow.in_place_returns:
            # What the component returns depends on state: the browser renders it, as one block
            if plan.root_slot is None:
                plan.root_slot = self._next_block_id()
                plan.component.uses_blocks = True
                plan.blocks.append({"slot": plan.root_slot, "tree": flow.root, "guard": True})
            slot = plan.root_slot
            html = "''" if value is None else f"__LynRawHtml.render_value({self._compile_python_expr_with_jsx(value, comp, None)})"
            return self._wrap_island_return(
                f"__LynRawHtml('<!--pe:b:{slot}-->' + {html} + '<!--/pe:b:{slot}-->')", comp, plan, contents=True
            )
        mark = flow.marks.get(id(stmt))
        reached = f"{_REACHED_MARK}{mark.id}\n{line_mark(stmt)}\n" if mark is not None and stmt is not None else ""
        if value is None:
            return f"{reached}return __LynRawHtml('')"
        self._enter(stmt)  # type: ignore[arg-type]
        rendered = self._compile_python_expr_with_jsx(value, comp, plan, is_root=True)
        empty = isinstance(value, ast.Constant) and value.value is None
        return reached + self._wrap_island_return(rendered, comp, plan, contents=empty)

    def _emit_if(
        self,
        if_node: ast.If,
        comp: ComponentDef,
        plan: IslandPlan | None,
        state_var_names: set[str],
    ) -> str:
        def body(stmts: list[ast.stmt]) -> str:
            chunks = [line_mark(s) + "\n" + self._emit_component_stmt(s, comp, plan, state_var_names) for s in stmts]
            return _indented("\n".join(chunks))

        lines: list[str] = [f"if {self._emit_test(if_node, plan)}:", body(if_node.body)]
        if len(if_node.orelse) == 1 and isinstance(if_node.orelse[0], ast.If):
            lines.append(line_mark(if_node.orelse[0]) + "\nel" + self._emit_if(if_node.orelse[0], comp, plan, state_var_names))
        elif if_node.orelse:
            lines.extend(["else:", body(if_node.orelse)])
        return "\n".join(lines)

    def _emit_test(self, if_node: ast.If, plan: IslandPlan | None) -> str:
        """The condition of an if; where the server decides part of it for the browser, that part asks __lyn_if()."""
        source = self._source(if_node.test)
        test = self._flow.tests.get(id(if_node)) if self._flow is not None else None
        if test is None or plan is None or not test.decisions():
            return source

        def part(t: Any) -> str:
            if t[0] == "decided":
                plan.decisions[t[1].id] = self._source(t[1].expr)  # type: ignore[union-attr]
                return f"__lyn_if({t[1].id})"
            if t[0] == "state":
                return f"({self._source(t[1])})"
            if t[0] == "not":
                return f"(not {part(t[1])})"
            return f"({f' {t[0]} '.join(part(x) for x in t[1])})"

        plan.tests.append((source, part(test.parts), {d.id for d in test.decisions()}))
        return f"__LYN_TEST_{len(plan.tests) - 1}__"

    def _source(self, node: ast.AST) -> str:
        code = self._replace_jsx_in_python(self._slice(node), None)
        return f"({code})" if _NL in code else code  # (its brackets aren't part of an expression: `if (a and⏎b):`)

    def _expression(self, code: str, line: int) -> str:
        """The code of an expression in the markup, for a place inside brackets."""
        return _place(line) + self._replace_jsx_in_python(_inside(code), None)

    def _emit_compound(
        self, stmt: ast.stmt, comp: ComponentDef, plan: IslandPlan | None, state_var_names: set[str]
    ) -> str:
        """A loop, with, try or match with a return inside: that return renders the island too."""

        def body(stmts: list[ast.stmt], indent: str = "    ") -> str:
            chunks: list[str] = []
            for s in stmts:
                if has_return(s) and not isinstance(s, (ast.Return, ast.If, ast.FunctionDef)):
                    code = self._emit_compound(s, comp, plan, state_var_names)
                else:
                    code = self._emit_component_stmt(s, comp, plan, state_var_names)
                chunks.append(line_mark(s) + "\n" + code)
            return _indented("\n".join(chunks), indent)

        def header(node: ast.AST) -> str:
            """The statement's first line: the statement without its blocks."""
            return self._bare(ast.unparse(ast.copy_location(node, stmt))).split("\n", 1)[0]

        stub: list[ast.stmt] = [ast.Pass()]
        lines: list[str] = []
        if isinstance(stmt, (ast.For, ast.AsyncFor)):
            lines = [header(type(stmt)(target=stmt.target, iter=stmt.iter, body=stub, orelse=[])), body(stmt.body)]
        elif isinstance(stmt, ast.While):
            lines = [header(ast.While(test=stmt.test, body=stub, orelse=[])), body(stmt.body)]
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            lines = [header(type(stmt)(items=stmt.items, body=stub)), body(stmt.body)]
        elif isinstance(stmt, ast.Match):
            lines = [f"match {self._source(stmt.subject)}:"]
            for case in stmt.cases:
                guard = f" if {self._source(case.guard)}" if case.guard is not None else ""
                lines.append(f"    case {ast.unparse(case.pattern)}{guard}:")
                lines.append(body(case.body, "        "))
        else:  # try
            lines = ["try:", body(stmt.body)]  # type: ignore[attr-defined]
            star = "*" if type(stmt).__name__ == "TryStar" else ""
            for h in stmt.handlers:  # type: ignore[attr-defined]
                what = f" {self._source(h.type)}" if h.type is not None else ""
                lines.append(f"except{star}{what}{f' as {h.name}' if h.name else ''}:")
                lines.append(body(h.body))
        if getattr(stmt, "orelse", None):
            lines.extend(["else:", body(stmt.orelse)])  # type: ignore[attr-defined]
        if getattr(stmt, "finalbody", None):
            lines.extend(["finally:", body(stmt.finalbody)])  # type: ignore[attr-defined]
        mark = self._flow.marks.get(id(stmt))
        if mark is not None:
            lines.append(f"{_REACHED_MARK}{mark.id}")
        return "\n".join(lines)

    def _bare(self, code: str) -> str:
        """Unparsed code with its markup compiled."""
        return self._replace_jsx_in_python(re.sub(r"__lyn_jsx__\(\d+\)", lambda m: f"({m.group(0)})", code), None)

    def _contains_return(self, node: ast.AST) -> bool:
        return has_return(node)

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

    def _wrap_island_return(
        self, rendered_expr: str, comp: ComponentDef, plan: IslandPlan | None, contents: bool = False
    ) -> str:
        if comp.is_interactive and plan is not None:
            return "\n".join(
                [
                    f"__lyn_html = ({rendered_expr})",
                    _SEND_MARK,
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
                    *(["    contents=True,"] if contents else []),
                    ")",
                ]
            )
        return f"return __LynRawHtml.wrap(({rendered_expr}))"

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
            node = self._jsx_nodes[jid]
            last = node.line + len(re.findall(rf"[\n{_NL}]", match.group(2)))
            return f"({self._emit_jsx_python(node, plan, is_root=is_root)}{_place(last)})"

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
        select_value: str | None = None
        perm_cond: str | None = None

        for attr in el.attrs:
            if attr.name == "permission":
                if attr.kind == "string":
                    perm_cond = f"is_allowed({attr.value!r})"
                elif attr.kind == "expr":
                    perm_val = self._expression(attr.value, attr.code_line)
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
                plan.events.append({"el": el_id, "event": ev_name, "code": attr.value, "line": attr.line, **self._handler_binding()})
                continue

            if attr.name == "html":
                if plan is not None and self._expr_reactive(attr.value):
                    if el_id is None:
                        el_id = self._next_el_id()
                    plan.attrs.append({"el": el_id, "attr": "html", "code": attr.value, "line": attr.line, **self._binding})
                attr_parts.append(json.dumps(' data-pe-html=""'))
                raw_html_expr = (
                    json.dumps(attr.value)
                    if attr.kind == "string"
                    else f"({self._expression(attr.value, attr.code_line)})"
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

            if tag.lower() in ("textarea", "select") and attr.name == "value":
                # Neither has a value attribute: the server writes the value as the textarea's content, and marks the
                # select's option
                if attr.kind == "expr":
                    if plan is not None and self._expr_reactive(attr.value):
                        if el_id is None:
                            el_id = self._next_el_id()
                        plan.attrs.append({"el": el_id, "attr": "value", "code": attr.value, "line": attr.line, **self._binding})
                    field_value = f"({self._expression(attr.value, attr.code_line)})"
                else:
                    field_value = json.dumps(attr.value if attr.kind == "string" else "")
                if tag.lower() == "textarea":
                    textarea_value = field_value
                else:
                    select_value = field_value
                continue

            if attr.kind == "bool":
                attr_parts.append(json.dumps(f" {html_name}"))
            elif attr.kind == "string":
                attr_parts.append(f"__LynRawHtml.attr({html_name!r}, {json.dumps(attr.value)})")
            elif attr.kind == "expr":
                if plan is not None and self._expr_reactive(attr.value):
                    if el_id is None:
                        el_id = self._next_el_id()
                    plan.attrs.append({"el": el_id, "attr": attr.name, "code": attr.value, "line": attr.line, **self._binding})
                py_val = self._expression(attr.value, attr.code_line)
                attr_parts.append(f"__LynRawHtml.attr({html_name!r}, ({py_val}))")

        if el_id is not None:
            attr_parts.append(json.dumps(f' data-pe-e="{el_id}"'))

        open_chunks = [json.dumps(f"<{tag}")] + [f"({ap})" for ap in attr_parts] + ['">"']
        open_tag = " + ".join(open_chunks)

        if is_void:
            rendered = f"__LynRawHtml({open_tag})"
        elif textarea_value is not None:
            rendered = f"__LynRawHtml({open_tag} + __LynRawHtml.textarea_value({textarea_value}) + {json.dumps(f'</{tag}>')})"
        elif select_value is not None:
            if raw_html_expr is not None:
                options = f"__LynRawHtml(__LynRawHtml.inner_html({raw_html_expr}))"
            else:
                options = f"__LynRawHtml.join([{', '.join(self._emit_jsx_python(c, plan) for c in el.children)}])"
            rendered = f"__LynRawHtml({open_tag} + __LynRawHtml.select_options({select_value}, {options}) + {json.dumps(f'</{tag}>')})"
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

        if reactive and self._flow is not None and self._env is not None:
            has_jsx = self._flow.has_markup(self._flow.reader.parse(code, expr_node.line), self._env)
        if reactive and has_jsx:
            slot = self._next_block_id()
            plan.blocks.append({"slot": slot, "code": code, "line": expr_node.line, **self._binding})  # type: ignore[union-attr]
            plan.component.uses_blocks = True  # type: ignore[union-attr]
            ssr_expr = self._expression(code, expr_node.code_line)
            return (
                f"__LynRawHtml('<!--pe:b:{slot}-->' + __LynRawHtml.render_value({ssr_expr}) + '<!--/pe:b:{slot}-->')"
            )
        if reactive:
            slot = self._next_text_id()
            plan.texts.append({"slot": slot, "code": code, "line": expr_node.line, **self._binding})  # type: ignore[union-attr]
            ssr_expr = self._expression(code, expr_node.code_line)
            # The closing marker keeps static text after the value out of the value's text node.
            return f"__LynRawHtml('<!--pe:t:{slot}-->' + __LynRawHtml.render_value({ssr_expr}) + '<!--/pe:t:{slot}-->')"

        ssr_expr = self._expression(code, expr_node.code_line)
        return f"__LynRawHtml(__LynRawHtml.render_value({ssr_expr}))"

    def _emit_component_tag_python(self, comp_node: ComponentNode, plan: IslandPlan | None) -> str:
        reactive_props = plan is not None and any(a.kind == "expr" and self._expr_reactive(a.value) for a in comp_node.attrs)
        call_py = self._build_component_call_python(comp_node)

        if reactive_props and plan is not None:
            slot = self._next_block_id()
            j_id = len(self._jsx_nodes)
            self._jsx_nodes.append(comp_node)
            plan.blocks.append({"slot": slot, "code": f"__lyn_jsx__({j_id})", "line": comp_node.line, **self._binding})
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
                    perm_arg = f"({self._expression(a.value, a.code_line)})"
                continue
            if a.kind == "string":
                val_py = json.dumps(a.value)
            elif a.kind == "bool":
                val_py = "True"
            else:
                val_py = f"({self._expression(a.value, a.code_line)})"
            items.append(f"{a.name!r}: {val_py}")

        if comp_node.children:
            kids = [self._emit_jsx_python(c, None, is_root=False) for c in comp_node.children]
            items.append(f"'children': __LynRawHtml.join([{', '.join(kids)}])")

        perm_kw = f", permission={perm_arg}" if perm_arg is not None else ""
        return f"__LynCtx.call_component({_place(comp_node.line)}{comp_node.name!r}, globals(), {{{', '.join(items)}}}{perm_kw})"

    def _handler_binding(self) -> dict[str, Any]:
        """(a handler runs later, so it reads the locals as the component left them)"""
        return {**self._binding, "env": self._binding["handler_env"]} if self._binding else {}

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
        if self._flow is not None and self._env is not None:
            tree = self._flow.reader.parse(code, 1)
            return tree is not None and self._flow.expr_reactive(tree, self._env)
        if not self._reactive_names and "Page.path" not in code and "__lyn_jsx__(" not in code:
            return False
        if "Page.path" in code:
            return True
        try:
            tree = parse_expression(code)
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
            tree = parse_expression(init_code)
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
            ann = f": {_inside(p.annotation)}" if p.annotation else ""
            default = _inside(p.default_code or "")
            if p.kind == "req":
                parts.append(f"{p.name}{ann}")
            elif p.kind == "opt":
                parts.append(f"{p.name}{ann}={default}")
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
                parts.append(f"{p.name}{ann}={default}")
            elif p.kind == "keyrest":
                parts.append(f"**{p.name}")
        return ", ".join(parts)

    def _escape_static_text(self, s: str) -> str:
        return re.sub(r"&(?!#?[A-Za-z0-9]+;)", "&amp;", s).replace("<", "&lt;").replace(">", "&gt;")
