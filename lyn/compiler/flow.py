"""What a component's body computes, followed statement by statement through its `if`s.

The server runs the body once. The browser runs none of it: when state changes it recomputes only the values and the
markup that depend on it. Flow says what those are. It interprets the body symbolically, so at each statement every
local has a value the browser can compute again:

- a Leaf: the expression assigned to it, with the locals as they were there (`label = label + "!"` reads the old one);
- a Cond: `cond ? then : else`, where the branches of an `if` gave it different values;
- an Opaque: changed in a way the browser can't follow (a loop, `+=`, a `with`). Code that runs in the browser and
  reads one is a compile error at the line that did it.

What the component returns is such a tree too (Flow.root), when it depends on state, and so are Page.title(), head()
and redirect().

A condition that reads no state can't change in the browser: the server decides it (a Decision), and only its answer
is sent. Flow also keeps, for each statement, the decisions under which it is reached, as a formula. Props, state and
handlers that only a branch the server ruled out needs are left out of the page with it.
"""

from __future__ import annotations

import ast
import copy
import warnings
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, Callable, Iterator, Union

from ..errors import CompileError
from .jsx_ast import ComponentNode, ElementNode, ExprNode, FragmentNode

# --- formulas over decisions and conditions on state -----------------------------------------------------------------

# True, False, or the ways it can be true: sets of (id, wanted answer) that all hold. An id is a Decision's, or a
# negative number for a condition that reads state (Flow._atom): asked twice while the browser renders, it gives one
# answer, so after `if open and not admin: return ...` a guest can't come to what is behind `if open:`. Only the
# server's answers are known when the page is sent: f_decided() leaves the others out, at the end.
Formula = Union[bool, "frozenset[frozenset[tuple[int, bool]]]"]


# Beyond this many ways, what state says is forgotten: then more is sent, never less
MAX_WAYS = 400


def f_lit(decision: int, wanted: bool) -> Formula:
    return frozenset({frozenset({(decision, wanted)})})


def _formula(ways: set[frozenset[tuple[int, bool]]]) -> Formula:
    """The ways without those that another covers, and with two that differ in one answer joined."""
    out: set[frozenset[tuple[int, bool]]] = set()
    todo = sorted(ways, key=len, reverse=True)
    while todo:
        way = todo.pop()
        if any(x <= way for x in out):
            continue
        joined = next((way - {(k, v)} for k, v in way if (way - {(k, v)}) | {(k, not v)} in out), None)
        if joined is not None:
            todo.append(joined)
            continue
        out = {x for x in out if not way <= x}
        out.add(way)
    if frozenset() in out:
        return True
    return frozenset(out) if out else False


@lru_cache(maxsize=4096)
def f_and(a: Formula, b: Formula) -> Formula:
    if a is False or b is False:
        return False
    if a is True or a == b:
        return b
    if b is True:
        return a
    assert isinstance(a, frozenset) and isinstance(b, frozenset)
    if len(a) * len(b) > MAX_WAYS and (f_decided(a) != a or f_decided(b) != b):
        return f_and(f_decided(a), f_decided(b))
    both = {x | y for x in a for y in b}
    return _formula({w for w in both if not any((k, not v) in w for k, v in w)})


@lru_cache(maxsize=4096)
def f_or(a: Formula, b: Formula) -> Formula:
    if a is True or b is True:
        return True
    if a is False or a == b:
        return b
    if b is False:
        return a
    assert isinstance(a, frozenset) and isinstance(b, frozenset)
    if len(a) + len(b) > MAX_WAYS and (f_decided(a) != a or f_decided(b) != b):
        return f_or(f_decided(a), f_decided(b))
    return _formula({*a, *b})


@lru_cache(maxsize=4096)
def f_decided(f: Formula) -> Formula:
    """What the server must have answered for a formula to be true in some state."""
    if isinstance(f, bool):
        return f
    return _formula({frozenset((k, v) for k, v in way if k >= 0) for way in f})


def f_ways(f: Formula) -> list[list[tuple[int, bool]]]:
    """A formula that isn't just True or False, in the order the component asks."""
    return sorted(sorted(way) for way in f) if isinstance(f, frozenset) else []


def f_lits(f: Formula) -> set[int]:
    """The decisions a formula asks for."""
    return {k for way in f_ways(f) for k, _ in way if k >= 0}


# --- values ----------------------------------------------------------------------------------------------------------


@dataclass(eq=False)
class Base:
    """A name the browser has itself: state, a prop, call()'s run, a function written in the component."""

    kind: str  # "state" | "runner" | "prop" | "handler"
    node: ast.AST | None = None
    late: bool = False  # declared where the server may not come, because of state


@dataclass(eq=False)
class Leaf:
    expr: ast.AST
    env: dict[str, Any]
    stmt: ast.stmt | None
    late: bool = False  # assigned where the server may not come, because of state
    born: int = 0  # when its local got it (Flow._seq)
    memo: tuple[int, bool] | None = None


@dataclass(eq=False)
class Cond:
    test: Test
    then: Any
    orelse: Any
    late: bool = False  # assigned where the server may not come, because of state
    born: int = 0  # when its local got it (Flow._seq)
    memo: tuple[int, bool] | None = None
    # The formulas under which each branch comes to its end, so to the code that reads this: after
    # `if open: if not admin: return ...; label = secret`, a guest never has the label
    passes: tuple[Formula, Formula] = (True, True)

    def guard(self, outcome: bool) -> Formula:
        return f_and(may_be(self.test.parts, outcome), self.passes[0 if outcome else 1])


@dataclass(eq=False)
class Opaque:
    message: str
    node: ast.AST
    reactive: bool
    page: bool = False
    late: bool = False  # assigned where the server may not come, because of state
    born: int = 0  # when its local got it (Flow._seq)


@dataclass(eq=False)
class Unset:
    name: str
    late: bool = False  # assigned where the server may not come, because of state
    born: int = 0  # when its local got it (Flow._seq)


@dataclass(eq=False)
class Halt:
    """Where a path of the component ends without a value: a `raise`."""


@dataclass(eq=False)
class Decision:
    """A condition that reads no state, or whether a statement was passed ("passed") or a return reached ("at")."""

    id: int
    kind: str  # "if" | "passed" | "at"
    expr: ast.expr | None = None
    env: dict[str, Any] = field(default_factory=dict)
    # Whether the server may come to the end of the component without having evaluated it
    forced: bool = False
    seq: int = 0
    problem: CompileError | None = None
    # Part of a condition the browser evaluates itself: it only says what can be read (see Flow.inline_parts)
    inline: bool = False


@dataclass(eq=False)
class Test:
    """A condition, split at its and/or/not: ("decided", Decision), ("state", expr, truth), ("and"|"or", [parts]),
    ("not", part). truth: the formulas under which a part that reads state can be true, and false."""

    parts: Any
    env: dict[str, Any]
    reactive: bool

    def decisions(self) -> list[Decision]:
        out: list[Decision] = []

        def walk(t: Any) -> None:
            if t[0] == "decided":
                out.append(t[1])
            elif t[0] in ("and", "or"):
                for x in t[1]:
                    walk(x)
            elif t[0] == "not":
                walk(t[1])

        walk(self.parts)
        return out


def may_be(parts: Any, outcome: bool) -> Formula:
    """The answers with which a condition can come out as `outcome`."""
    if parts[0] == "decided":
        return f_lit(parts[1].id, outcome)
    if parts[0] == "state":
        return parts[2][0 if outcome else 1]
    if parts[0] == "known":
        return parts[1] is outcome
    if parts[0] == "not":
        return may_be(parts[1], not outcome)
    every = (parts[0] == "and") == outcome
    out: Formula = every
    for x in parts[1]:
        out = f_and(out, may_be(x, outcome)) if every else f_or(out, may_be(x, outcome))
    return out


# --- reading code ----------------------------------------------------------------------------------------------------

# Methods that change the list, dict or set they are called on
MUTATING_METHODS = frozenset(
    {
        "append", "appendleft", "extend", "insert", "remove", "clear", "sort", "reverse", "pop", "popitem", "popleft",
        "update", "setdefault", "add", "discard", "difference_update", "intersection_update",
        "symmetric_difference_update",
    }
)
_DEFS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
_COMPS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
_LOOPS = (ast.For, ast.AsyncFor, ast.While)
_TRY = tuple(t for t in (ast.Try, getattr(ast, "TryStar", None)) if t is not None)
# What code for the browser can read that changes by itself
_OF_THE_BROWSER = frozenset({"window", "document", "navigator", "location", "history", "localStorage", "sessionStorage", "Math", "Date", "next"})
PAGE_EFFECTS = ("title", "head", "redirect")


def is_event(name: str) -> bool:
    return len(name) > 2 and name.startswith("on") and "A" <= name[2] <= "Z"


def jsx_id(node: ast.AST) -> int | None:
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "__lyn_jsx__"
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and isinstance(node.args[0].value, int)
    ):
        return node.args[0].value
    return None


def page_call(node: ast.AST) -> str | None:
    """`title` for a call Page.title(...)."""
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "Page"
    ):
        return node.func.attr
    return None


def in_scope(node: ast.AST, into_comps: bool = True) -> Iterator[ast.AST]:
    """ast.walk() in source order, without the bodies of lambdas and nested defs, which run later if at all."""
    yield node
    if isinstance(node, ast.Lambda):
        return
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.Lambda, *_DEFS)) or (not into_comps and isinstance(child, _COMPS)):
            continue
        yield from in_scope(child, into_comps)


def has_return(node: ast.AST, kinds: tuple[type, ...] = (ast.Return,)) -> bool:
    return not isinstance(node, _DEFS) and any(isinstance(n, kinds) for n in in_scope(node))


def operator(st: ast.AugAssign) -> str:
    """`//` for `x //= y`."""
    return ast.unparse(ast.BinOp(left=ast.Name(id="x"), op=st.op, right=ast.Name(id="x")))[2:-2]


def target_names(t: ast.AST) -> Iterator[str]:
    if isinstance(t, ast.Name):
        yield t.id
    elif isinstance(t, (ast.Tuple, ast.List)):
        for el in t.elts:
            yield from target_names(el)
    elif isinstance(t, ast.Starred):
        yield from target_names(t.value)


def root_name(node: ast.AST) -> str | None:
    """`groups` for groups[k].items and groups.setdefault(k, [])."""
    while True:
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, (ast.Attribute, ast.Subscript)):
            node = node.value
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            node = node.func.value
        else:
            return None


def stored_names(stmts: list[ast.stmt]) -> Iterator[tuple[str, ast.AST]]:
    """The names the statements assign in their own scope, in order, with the node that does."""
    for st in stmts:
        if isinstance(st, _DEFS):
            yield st.name, st
            continue
        # (a comprehension's targets are its own, but a := in one assigns the function's local)
        for n in in_scope(st, into_comps=False):
            if isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del)):
                yield n.id, n
            elif isinstance(n, ast.ExceptHandler) and n.name:
                yield n.name, n
            elif isinstance(n, (ast.Import, ast.ImportFrom)):
                for alias in n.names:
                    yield (alias.asname or alias.name).split(".")[0], n
            elif isinstance(n, (ast.MatchAs, ast.MatchStar)) and n.name:
                yield n.name, n
            elif isinstance(n, ast.MatchMapping) and n.rest:
                yield n.rest, n
            elif isinstance(n, _DEFS) and n is not st:
                yield n.name, n
        for n in in_scope(st):
            if isinstance(n, _COMPS):
                for w in in_scope(n):
                    if isinstance(w, ast.NamedExpr):
                        yield w.target.id, w


class Reader:
    """Finds the names code reads, markup included."""

    def __init__(self, jsx_nodes: list[Any]) -> None:
        self._jsx = jsx_nodes
        self._parsed: dict[tuple[str, int], ast.expr | None] = {}

    def node(self, jid: int) -> Any:
        return self._jsx[jid]

    def parse(self, code: str, line: int) -> ast.expr | None:
        key = (code, line)
        if key not in self._parsed:
            try:
                tree = ast.parse(code, mode="eval")
                ast.increment_lineno(tree, max(0, int(line or 1) - 1))
                self._parsed[key] = tree.body
            except SyntaxError:
                self._parsed[key] = None
        return self._parsed[key]

    def reads(
        self, node: ast.AST | None, *, markup: bool = False, handlers: bool = False, bound: frozenset[str] = frozenset()
    ) -> Iterator[tuple[str, ast.AST, bool]]:
        """(name, node, whether it is called) for each name read from outside node. `markup` looks into its JSX too,
        `handlers` into the event handlers there."""
        if node is None:
            return
        jid = jsx_id(node)
        if jid is not None:
            if markup:
                yield from self.jsx_reads(self._jsx[jid], handlers=handlers, bound=bound)
            return
        if isinstance(node, ast.Name):
            if isinstance(node.ctx, ast.Load) and node.id not in bound:
                yield node.id, node, False
            return
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id not in bound:
                yield node.func.id, node.func, True
            for child in [*node.args, *(kw.value for kw in node.keywords)]:
                yield from self.reads(child, markup=markup, handlers=handlers, bound=bound)
            return
        if isinstance(node, (ast.Lambda, ast.FunctionDef, ast.AsyncFunctionDef)):
            a = node.args
            for dflt in [*a.defaults, *(d for d in a.kw_defaults if d is not None)]:
                yield from self.reads(dflt, markup=markup, handlers=handlers, bound=bound)
            own = {x.arg for x in (*a.posonlyargs, *a.args, *a.kwonlyargs)}
            own |= {x.arg for x in (a.vararg, a.kwarg) if x is not None}
            body = node.body if isinstance(node.body, list) else [node.body]
            for child in body:
                yield from self.reads(child, markup=markup, handlers=handlers, bound=bound | own)
            return
        if isinstance(node, _COMPS):
            inner = bound
            for gen in node.generators:
                yield from self.reads(gen.iter, markup=markup, handlers=handlers, bound=inner)
                inner = inner | set(target_names(gen.target))
                for cond in gen.ifs:
                    yield from self.reads(cond, markup=markup, handlers=handlers, bound=inner)
            for part in (node.key, node.value) if isinstance(node, ast.DictComp) else (node.elt,):
                yield from self.reads(part, markup=markup, handlers=handlers, bound=inner)
            return
        for child in ast.iter_child_nodes(node):
            yield from self.reads(child, markup=markup, handlers=handlers, bound=bound)

    def jsx_reads(self, jnode: Any, *, handlers: bool, bound: frozenset[str]) -> Iterator[tuple[str, ast.AST, bool]]:
        for attr_name, code, _ in self.jsx_code(jnode):
            if handlers or attr_name is None or not is_event(attr_name):
                yield from self.reads(code, markup=True, handlers=handlers, bound=bound)

    def jsx_code(self, jnode: Any) -> Iterator[tuple[str | None, ast.expr, Any]]:
        """(attribute name or None, its code, the node) for each {...} of the markup, not into the markup of those."""
        if isinstance(jnode, (ElementNode, ComponentNode)):
            for a in jnode.attrs:
                if a.kind == "expr":
                    code = self.parse(a.value, a.line)
                    if code is not None:
                        yield a.name, code, a
        if isinstance(jnode, (ElementNode, ComponentNode, FragmentNode)):
            for c in jnode.children:
                yield from self.jsx_code(c)
        elif isinstance(jnode, ExprNode):
            code = self.parse(jnode.code, jnode.line)
            if code is not None:
                yield None, code, jnode

    def has_jsx(self, node: ast.AST | None) -> bool:
        return node is not None and any(jsx_id(n) is not None for n in ast.walk(node))

    def has_events(self, node: ast.AST | None) -> bool:
        """Whether the markup in node has an event handler."""

        def in_jsx(j: Any) -> bool:
            if isinstance(j, (ElementNode, ComponentNode)) and any(is_event(a.name) for a in j.attrs):
                return True
            if isinstance(j, (ElementNode, ComponentNode, FragmentNode)) and any(in_jsx(c) for c in j.children):
                return True
            return any(self.has_events(code) for _, code, _ in self.jsx_code(j))

        return node is not None and any(
            in_jsx(self._jsx[jid]) for jid in (jsx_id(n) for n in ast.walk(node)) if jid is not None
        )


# --- rewriting what has a simpler form -------------------------------------------------------------------------------


def plain_assignments(stmts: list[ast.stmt]) -> None:
    """`label: str = x` as `label = x`, in place, in the statements and those inside them (its source stays)."""
    for i, st in enumerate(stmts):
        if isinstance(st, ast.AnnAssign) and st.value is not None and isinstance(st.target, ast.Name):
            stmts[i] = ast.copy_location(ast.Assign(targets=[st.target], value=st.value), st)
        elif not isinstance(st, _DEFS):
            for body in _bodies(st):
                plain_assignments(body)


def computed_states(def_node: ast.FunctionDef, reader: Reader, source: str, fail: Callable[[str, ast.AST], CompileError]) -> str:
    """`x = state(init)` as `x = (init)`, in place, when the component's body assigns x too: such a variable is computed,
    so from here on it is an ordinary local, which the browser recomputes when it depends on state. One that the
    browser's code changes as well is an error: the next change of state would overwrite what the handler set.
    Returns the source with the same change; everything in it stays where it was."""

    def declares(st: ast.stmt) -> str | None:
        value = getattr(st, "value", None)
        if isinstance(st, ast.Assign) and isinstance(value, ast.Call) and isinstance(value.func, ast.Name):
            return value.func.id if value.func.id in ("state", "context", "live", "call") else None
        return None

    declared = [name for st in def_node.body if isinstance(st, ast.Assign) and declares(st) for name in target_names(st.targets[0])]
    stored = list(stored_names(def_node.body))
    for st in def_node.body:
        if not isinstance(st, ast.Assign) or not isinstance(st.value, ast.Call) or declares(st) != "state":
            continue
        target, call = st.targets[0], st.value
        if len(st.targets) != 1 or not isinstance(target, ast.Name):
            continue
        assigned = next((n for name, n in stored if name == target.id and n is not target), None)
        if assigned is None or declared.count(target.id) > 1:
            continue
        if any(_changes(b, target.id, reader, False) for b in def_node.body):
            raise fail(
                f'state variable "{target.id}" is computed in the component body and also changed in an event handler. '
                "Change it in one place: compute it in the body, or let handlers change it and compute a second "
                "variable from it",
                assigned,
            )
        source = _without_call(source, call, call.args[0] if call.args else None)
        st.value = call.args[0] if call.args else ast.copy_location(ast.Constant(value=None), call)
    return source


def _without_call(source: str, call: ast.Call, init: ast.expr | None) -> str:
    """The source with `state(init)` as `(init)`, or `state()` as `None`, and spaces for the rest of the call."""
    lines = source.encode().splitlines(keepends=True)
    starts = [0]
    for line in lines:
        starts.append(starts[-1] + len(line))
    out = bytearray(b"".join(lines))

    def at(line: int | None, col: int | None) -> int:
        return starts[(line or 1) - 1] + (col or 0)

    def blank(a: int, b: int) -> None:
        out[a:b] = bytes(c if c in b"\r\n" else 32 for c in out[a:b])

    start, end = at(call.lineno, call.col_offset), at(call.end_lineno, call.end_col_offset)
    if init is None:
        blank(start, end)
        out[start : start + 4] = b"None"
    else:
        blank(start, at(call.func.end_lineno, call.func.end_col_offset))
        # From the first comma after the value: `state((1, 2),)` isn't the tuple ((1, 2),)
        i, stop = at(init.end_lineno, init.end_col_offset), end - 1
        while i < stop and out[i : i + 1] != b",":
            i = out.find(b"\n", i, stop) if out[i : i + 1] == b"#" else i + 1
            if i < 0:
                break
        else:
            blank(i, stop)
    return out.decode()


def _changes(node: ast.AST, name: str, reader: Reader, later: bool) -> bool:
    """Whether code that runs in the browser when something happens changes the variable: a lambda or a def in node, or
    an event handler in its markup. `later`: node is such code."""
    if isinstance(node, (ast.Lambda, ast.FunctionDef, ast.AsyncFunctionDef)):
        a = node.args
        if any(_changes(d, name, reader, later) for d in (*a.defaults, *(d for d in a.kw_defaults if d is not None))):
            return True
        if any(x is not None and x.arg == name for x in (*a.posonlyargs, *a.args, *a.kwonlyargs, a.vararg, a.kwarg)):
            return False
        return any(_changes(x, name, reader, True) for x in (node.body if isinstance(node.body, list) else [node.body]))
    jid = jsx_id(node)
    if jid is not None:
        return any(_changes(code, name, reader, attr is not None and is_event(attr)) for attr, code, _ in reader.jsx_code(reader.node(jid)))
    if isinstance(node, _COMPS) and any(name in target_names(g.target) for g in node.generators):
        # (the name is the comprehension's own in it)
        return _changes(node.generators[0].iter, name, reader, later)
    if later:
        if isinstance(node, ast.Name) and node.id == name and isinstance(node.ctx, (ast.Store, ast.Del)):
            return True
        if isinstance(node, (ast.Attribute, ast.Subscript)) and isinstance(node.ctx, (ast.Store, ast.Del)) and root_name(node) == name:
            return True
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in MUTATING_METHODS
            and root_name(node.func.value) == name
        ):
            return True
    return any(_changes(child, name, reader, later) for child in ast.iter_child_nodes(node))


def _bodies(st: ast.stmt) -> Iterator[list[ast.stmt]]:
    for name in ("body", "orelse", "finalbody"):
        sub = getattr(st, name, None)
        if isinstance(sub, list) and sub and isinstance(sub[0], ast.stmt):
            yield sub
    for h in getattr(st, "handlers", []):
        yield h.body
    for c in getattr(st, "cases", []):
        yield c.body


def _at(node: Any, where: ast.AST) -> Any:
    """node (made here, so it has no source of its own) with where's position."""
    for n in ast.walk(node):
        if not hasattr(n, "lineno") and isinstance(n, (ast.expr, ast.stmt)):
            n.lineno, n.col_offset = where.lineno, where.col_offset  # type: ignore[attr-defined]
    return node


def _replaced(node: Any, old: ast.AST, new: ast.AST) -> Any:
    """A copy of node with new where old is."""
    if node is old:
        return new
    if isinstance(node, list):
        return [_replaced(x, old, new) for x in node]
    if not isinstance(node, ast.AST):
        return node
    out = copy.copy(node)
    for name, value in ast.iter_fields(node):
        if isinstance(value, (ast.AST, list)):
            setattr(out, name, _replaced(value, old, new))
    return out


def _against(node: ast.AST) -> tuple[ast.expr, bool | None, bool] | None:
    """(x, the literal, whether they are the same when node is true) for x compared with True, False or None."""
    if not isinstance(node, ast.Compare) or len(node.ops) != 1:
        return None
    op = node.ops[0]
    if not isinstance(op, (ast.Is, ast.IsNot, ast.Eq, ast.NotEq)):
        return None
    for x, other in ((node.left, node.comparators[0]), (node.comparators[0], node.left)):
        if isinstance(other, ast.Constant) and (other.value is None or isinstance(other.value, bool)):
            return x, other.value, isinstance(op, (ast.Is, ast.Eq))
    return None


def _leaves(stmts: list[ast.stmt]) -> bool:
    """Whether the end of the statements is never reached."""
    return any(
        isinstance(st, (ast.Return, ast.Raise)) or isinstance(st, ast.If) and _leaves(st.body) and _leaves(st.orelse)
        for st in stmts
    )


def _number(node: ast.AST) -> float | None:
    """The value of a number written in the code."""
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        v = _number(node.operand)
        return None if v is None else -v
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return node.value
    return None


_MIRRORED: dict[type, type] = {ast.Lt: ast.Gt, ast.Gt: ast.Lt, ast.LtE: ast.GtE, ast.GtE: ast.LtE}
_SWAPS = (ast.Eq, ast.NotEq, ast.Is, ast.IsNot, *_MIRRORED)
_OPPOSITES: dict[type, type] = {ast.NotEq: ast.Eq, ast.IsNot: ast.Is, ast.NotIn: ast.In, ast.LtE: ast.Gt, ast.GtE: ast.Lt}


def _positive(node: ast.expr) -> tuple[ast.expr, bool]:
    """A comparison with what is written in the code on the right and without a negation, and whether it is then the
    opposite of node. (`<=` is only `not >` for what has an order: where a number is written, not for sets.)"""
    if not isinstance(node, ast.Compare) or len(node.ops) != 1:
        return node, False
    left, op, right = node.left, type(node.ops[0]), node.comparators[0]
    if isinstance(left, ast.Constant) and not isinstance(right, ast.Constant) and op in _SWAPS:
        left, op, right = right, _MIRRORED.get(op, op), left
    other = _OPPOSITES.get(op)
    if other is None or op in _MIRRORED and _number(right) is None:
        return ast.Compare(left=left, ops=[op()], comparators=[right]), False
    return ast.Compare(left=left, ops=[other()], comparators=[right]), True


def _says(node: ast.expr) -> tuple[ast.expr, bool, bool] | None:
    """(x, o, t): when a comparison of x with something written in the code comes out as o, x is true (t) or not."""
    plain, flipped = _positive(node)
    if not isinstance(plain, ast.Compare) or len(plain.ops) != 1:
        return None
    x, op, right = plain.left, plain.ops[0], plain.comparators[0]
    number = _number(right)
    if isinstance(op, (ast.Eq, ast.Is)) and (isinstance(right, ast.Constant) or number is not None):
        return x, not flipped, bool(right.value) if isinstance(right, ast.Constant) else bool(number)
    if number is not None and (isinstance(op, ast.Gt) and number >= 0 or isinstance(op, ast.Lt) and number <= 0):
        return x, not flipped, True
    return None


def _asks_length(node: ast.expr) -> tuple[ast.expr, bool] | None:
    """(x, whether node is true when x isn't 0) for a comparison that asks if a length x is 0: `x > 0`, `x < 1`."""
    plain, flipped = _positive(node)
    if not isinstance(plain, ast.Compare) or len(plain.ops) != 1:
        return None
    op, number = plain.ops[0], _number(plain.comparators[0])
    if isinstance(op, ast.Gt) and number == 0:
        return plain.left, not flipped
    if isinstance(op, ast.Eq) and number == 0 or isinstance(op, ast.Lt) and number == 1:
        return plain.left, flipped
    return None


def branches_as_ifs(stmts: list[ast.stmt], reader: Reader, counter: list[int]) -> None:
    """Statements that choose without an `if`, written as one, in place: `return <A/> if c else <B/>`,
    `label = a if c else b`, `Page.title(x) if c else None`, and a `match` on plain values."""
    out: list[ast.stmt] = []
    for st in stmts:
        value = getattr(st, "value", None)
        made: ast.stmt | None = None
        if isinstance(st, ast.Return) and isinstance(value, ast.IfExp) and reader.has_jsx(value):
            made = ast.If(test=value.test, body=[ast.Return(value=value.body)], orelse=[ast.Return(value=value.orelse)])
        elif isinstance(st, ast.Assign) and isinstance(value, ast.IfExp) and all(isinstance(t, ast.Name) for t in st.targets):
            made = ast.If(
                test=value.test,
                body=[ast.Assign(targets=st.targets, value=value.body)],
                orelse=[ast.Assign(targets=st.targets, value=value.orelse)],
            )
        elif isinstance(st, ast.Expr) and isinstance(value, ast.IfExp) and _has_page_effect(value):
            made = ast.If(test=value.test, body=[ast.Expr(value=value.body)], orelse=[ast.Expr(value=value.orelse)])
        elif isinstance(st, ast.Expr) and isinstance(value, ast.BoolOp) and _has_page_effect(value.values[-1]):
            first: ast.expr = value.values[0] if len(value.values) == 2 else ast.BoolOp(op=value.op, values=value.values[:-1])
            if isinstance(value.op, ast.Or):
                first = ast.UnaryOp(op=ast.Not(), operand=first)
            made = ast.If(test=first, body=[ast.Expr(value=value.values[-1])], orelse=[])
        elif isinstance(st, ast.Match):
            made_list = _match_as_ifs(st, counter)
            if made_list is not None:
                for m in made_list:
                    _at(m, st)
                    for body in _bodies(m):
                        branches_as_ifs(body, reader, counter)
                out.extend(made_list)
                continue
        if made is not None:
            st = _at(made, st)
        if isinstance(st, ast.If):
            branches_as_ifs(st.body, reader, counter)
            branches_as_ifs(st.orelse, reader, counter)
        out.append(st)
    stmts[:] = out


def _has_page_effect(node: ast.AST) -> bool:
    return any(page_call(n) in PAGE_EFFECTS for n in in_scope(node))


def _match_as_ifs(st: ast.Match, counter: list[int]) -> list[ast.stmt] | None:
    """`match x: case "a" | "b": ... case _: ...` as if/elif/else; None when a pattern takes the value apart."""
    out: list[ast.stmt] = []
    subject = st.subject
    if not isinstance(subject, ast.Name):
        # Evaluated once, as match does
        counter[0] += 1
        name = f"__lyn_match{counter[0]}"
        out.append(ast.Assign(targets=[ast.Name(id=name, ctx=ast.Store())], value=subject))
        subject = ast.Name(id=name, ctx=ast.Load())

    def test(p: ast.pattern) -> ast.expr | bool | None:
        if isinstance(p, ast.MatchValue):
            return ast.Compare(left=_load(subject), ops=[ast.Eq()], comparators=[p.value])
        if isinstance(p, ast.MatchSingleton):
            return ast.Compare(left=_load(subject), ops=[ast.Is()], comparators=[ast.Constant(value=p.value)])
        if isinstance(p, ast.MatchAs) and p.pattern is None and p.name is None:
            return True
        if isinstance(p, ast.MatchOr):
            parts = [test(x) for x in p.patterns]
            if any(x is None for x in parts):
                return None
            return True if any(x is True for x in parts) else ast.BoolOp(op=ast.Or(), values=parts)  # type: ignore[arg-type]
        return None

    chain: list[ast.stmt] = []
    for case in reversed(st.cases):
        cond = test(case.pattern)
        if cond is None:
            return None
        if case.guard is not None:
            cond = case.guard if cond is True else ast.BoolOp(op=ast.And(), values=[cond, case.guard])
        if cond is True:
            chain = case.body
        else:
            node = ast.If(test=cond, body=case.body, orelse=chain)
            node.lineno, node.col_offset = case.pattern.lineno, case.pattern.col_offset
            chain = [node]
    return out + chain


def _load(name: ast.Name) -> ast.Name:
    return ast.Name(id=name.id, ctx=ast.Load())


# --- the body --------------------------------------------------------------------------------------------------------


@dataclass
class PageTree:
    kind: str
    tree: Any
    line: int


class Flow:
    """See the module's docstring. `bases` maps the statements that declare state, call()s and handlers to the names
    they give: [(name, Base)]."""

    MAX_PATHS = 500

    def __init__(
        self,
        def_node: ast.FunctionDef,
        params: list[str],
        bases: dict[int, list[tuple[str, Base]]],
        reader: Reader,
        file: str,
        helpers: dict[str, ast.FunctionDef] | None = None,
    ) -> None:
        self._helpers = helpers or {}  # the functions of the module
        self._atoms: dict[Any, int] = {}
        self.reader = reader
        self._file = file
        self._name = def_node.name
        self._bases = bases
        self.envs: dict[int, dict[str, Any]] = {}
        self.guards: dict[int, Formula] = {}
        self.tests: dict[int, Test] = {}
        self.decisions: list[Decision] = []
        # id(statement) -> the Decision that says it was passed, or that this return was reached
        self.marks: dict[int, Decision] = {}
        # Returns inside a loop, try, with or match that no state decides: rendered in place, not by the browser
        self.in_place_returns: set[int] = set()
        self.promoted: set[int] = set()
        self._unfollowed: dict[int, ast.AST] = {}
        self._epoch = 0  # of the answers value_reactive() remembers
        self._handlers_seen: set[int] = set()
        self._assigned: list[tuple[str, int]] = []
        self._seq = 0
        self._inline: dict[Any, Decision] = {}
        self._truths: dict[tuple[Any, bool], Formula] = {}
        # id(statement) -> the decisions in what it assigns: the server makes them there, with the locals it reads
        self.made_at: dict[int, list[Decision]] = {}
        self._head_calls: list[tuple[str, str, int]] = [("$title", "title", def_node.lineno)]
        self._returns: list[ast.Return] = []
        self.lambdas: list[ast.Lambda] = []

        env: dict[str, Any] = {p: Base("prop") for p in params}
        self.final, falls, _ = self._run(def_node.body, env, True, False)
        self.falls_through = not _leaves(def_node.body)
        self._check_decisions()
        self.root: Any = None
        self.pages: list[PageTree] = []
        self._build_root(def_node.body)
        self._promote(def_node)

    def _fail(self, message: str, node: ast.AST) -> CompileError:
        return CompileError(message, file=self._file, line=getattr(node, "lineno", 1), col=getattr(node, "col_offset", 0) + 1)

    def env_at(self, stmt: ast.AST) -> dict[str, Any]:
        return self.envs.get(id(stmt), self.final)

    def guard_at(self, stmt: ast.AST) -> Formula:
        return self.guards.get(id(stmt), True)

    # --- what depends on state ---

    def value_reactive(self, v: Any) -> bool:
        if v is None or isinstance(v, (Unset, Halt)):
            return False
        if isinstance(v, Base):
            if v.kind == "handler":
                return False  # (passing it on reads nothing; calling it does: see expr_reactive)
            return v.kind in ("state", "runner")
        if isinstance(v, Opaque):
            return v.reactive
        if v.memo is not None and v.memo[0] == self._epoch:
            return v.memo[1]
        v.memo = (self._epoch, False)
        if isinstance(v, Cond):
            out = v.test.reactive or self.value_reactive(v.then) or self.value_reactive(v.orelse)
        else:
            # (the browser writes what a Page call is given, markup too)
            whole = id(v.stmt) in self.promoted or isinstance(v.stmt, ast.Expr)
            out = self.expr_reactive(v.expr, v.env, markup=whole)
        v.memo = (self._epoch, out)
        return out

    def expr_reactive(self, node: ast.AST | None, env: dict[str, Any], *, markup: bool = True) -> bool:
        """Whether the value of an expression can change in the browser. With `markup`, markup in it that reads state
        or has handlers counts (the browser renders it with the expression); without, it is the value that does."""
        if node is None:
            return False
        for name, _, called in self.reader.reads(node, markup=markup):
            v = env.get(name)
            if self.value_reactive(v) or (called and isinstance(v, Base) and v.kind == "handler" and self._handler_reactive(v, env)):
                return True
        return self._reads_page_path(node, markup) or (markup and self.reader.has_events(node))

    def _reads_page_path(self, node: ast.AST, markup: bool) -> bool:
        for n in ast.walk(node):
            if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id == "Page" and n.attr == "path":
                return True
            jid = jsx_id(n) if markup else None
            if jid is not None and any(
                self._reads_page_path(code, True)
                for name, code, _ in self.reader.jsx_code(self.reader.node(jid))
                if name is None or not is_event(name)
            ):
                return True
        return False

    def _handler_reactive(self, v: Base, env: dict[str, Any]) -> bool:
        """Whether calling a function written in the component reads state."""
        if id(v) in self._handlers_seen:
            return False
        self._handlers_seen.add(id(v))
        try:
            return v.node is not None and self.expr_reactive(v.node, env)
        finally:
            self._handlers_seen.discard(id(v))

    def has_markup(self, node: ast.AST | None, env: dict[str, Any], seen: set[int] | None = None) -> bool:
        """Whether an expression's value can hold markup the browser makes, directly or through a local."""
        if node is None:
            return False
        if self.reader.has_jsx(node):
            return True
        seen = set() if seen is None else seen
        return any(self._value_markup(env.get(name), seen) for name, _, _ in self.reader.reads(node, markup=True))

    def _value_markup(self, v: Any, seen: set[int]) -> bool:
        if id(v) in seen:
            return False
        seen.add(id(v))
        if isinstance(v, Cond):
            return self._value_markup(v.then, seen) or self._value_markup(v.orelse, seen)
        if isinstance(v, Leaf):
            return self.has_markup(v.expr, v.env, seen)
        return isinstance(v, Base) and v.node is not None and self.reader.has_jsx(v.node)

    # --- running the body ---

    def _run(
        self, stmts: list[ast.stmt], env: dict[str, Any], guard: Formula, late: bool
    ) -> tuple[dict[str, Any], Formula, bool]:
        """The locals after the statements, the formula under which their end is reached (False: never), and whether
        a return that state decides is among them. `late`: the server may not come here, because of state."""
        left = False
        for st in stmts:
            self._seq += 1
            self.envs[id(st)] = env
            self.guards[id(st)] = guard
            if id(st) in self._bases:
                if late and any(b.kind != "handler" for _, b in self._bases[id(st)]):
                    raise self._fail(
                        "this comes after a return that depends on state: when the browser shows what is below it, "
                        "there would be no value for it. Move it above the first return",
                        st,
                    )
                for _, base in self._bases[id(st)]:
                    base.late = late
                env = {**env, **dict(self._bases[id(st)])}
                continue
            if isinstance(st, ast.Return):
                self._returns.append(st)
                env = self._walrus(st.value, env, late)
                self.envs[id(st)] = env
                guard = False
            elif isinstance(st, ast.Raise):
                guard = False
            elif isinstance(st, ast.If):
                env, guard, may_leave = self._run_if(st, env, guard, late)
                left = left or may_leave
                late = late or may_leave
            elif isinstance(st, ast.Assign):
                env = self._assign(st, self._walrus(st.value, env, late), late)
            elif isinstance(st, ast.Expr):
                env = self._expression(st, self._walrus(st.value, env, late), late)
            elif isinstance(st, (ast.Pass, ast.Global, ast.Nonlocal, ast.AnnAssign)):
                pass
            elif isinstance(st, (ast.AugAssign, *_DEFS, ast.Import, ast.ImportFrom, ast.Delete, ast.Assert)):
                env = self._opaque(st, env, late)
            else:
                env, guard = self._compound(st, env, guard, late)
        return env, guard, left

    def _set(self, env: dict[str, Any], name: str, value: Any, late: bool) -> dict[str, Any]:
        self._seq += 1
        old = env.get(name)
        if isinstance(old, Base) and old.kind in ("state", "runner"):
            what = "a call()'s run function" if old.kind == "runner" else "state"
            node = value.stmt if isinstance(value, Leaf) else value.node
            raise self._fail(
                f"{name} is {what}, so the component's body can't assign it: the body runs once, on the server. "
                f"Change state in an event handler, or give this value a name of its own",
                node,
            )
        self._assigned.append((name, self._seq))
        value.late = late
        value.born = self._seq
        return {**env, name: value}

    def _assign(self, st: ast.Assign, env: dict[str, Any], late: bool) -> dict[str, Any]:
        before = env
        pairs: list[tuple[str, ast.expr]] = []
        for t in st.targets:
            if isinstance(t, ast.Name):
                pairs.append((t.id, st.value))
            elif (
                isinstance(t, (ast.Tuple, ast.List))
                and isinstance(st.value, (ast.Tuple, ast.List))
                and len(t.elts) == len(st.value.elts)
                and all(isinstance(el, ast.Name) for el in t.elts)
                and not any(isinstance(el, ast.Starred) for el in st.value.elts)
            ):
                pairs.extend((el.id, v) for el, v in zip(t.elts, st.value.elts))  # type: ignore[attr-defined]
            else:
                return self._opaque(st, env, late)
        for name, value in pairs:
            if isinstance(value, ast.Lambda):
                self.lambdas.append(value)
            env = self._set(env, name, Leaf(value, before, st), late)
        return env

    def _expression(self, st: ast.Expr, env: dict[str, Any], late: bool) -> dict[str, Any]:
        kind = page_call(st.value)
        if kind in PAGE_EFFECTS:
            assert isinstance(st.value, ast.Call)
            if not st.value.args:
                return env
            name = "$title"
            if kind != "title":
                name = f"${kind}{len(self._head_calls)}"
                self._head_calls.append((name, kind, st.lineno))
            else:
                self._head_calls[0] = (name, kind, st.lineno)
            shown, at = st.value.args[0], env
            while isinstance(shown, ast.Name) and isinstance(at.get(shown.id), Leaf) and self.reader.has_jsx(at[shown.id].expr):
                shown, at = at[shown.id].expr, at[shown.id].env  # tags kept in a local
            return self._set(env, name, Leaf(shown, at, st), late)
        return self._opaque(st, env, late)

    def _walrus(self, node: ast.AST | None, env: dict[str, Any], late: bool) -> dict[str, Any]:
        """The locals after the `:=` in an expression."""
        if node is None:
            return env
        for n in in_scope(node):
            if isinstance(n, ast.NamedExpr):
                name = n.target.id
                env = self._set(
                    env,
                    name,
                    Opaque(
                        f"{name} depends on state, but it is assigned with := inside an expression, which the browser "
                        f"can't follow. Assign it in a statement of its own: {name} = ...",
                        n,
                        self.expr_reactive(n.value, env),
                    ),
                    late,
                )
        return env

    def _run_if(
        self, st: ast.If, env: dict[str, Any], guard: Formula, late: bool
    ) -> tuple[dict[str, Any], Formula, bool]:
        env = self._walrus(st.test, env, late)
        test = self._test(st.test, env, late)
        self.tests[id(st)] = test
        inner = late or test.reactive
        then_env, then_falls, then_left = self._run(st.body, env, f_and(guard, may_be(test.parts, True)), inner)
        else_env, else_falls, else_left = self._run(st.orelse, env, f_and(guard, may_be(test.parts, False)), inner)
        if any(has_return(s, (ast.Return, ast.Raise)) for s in (*st.body, *st.orelse)):
            after = f_or(then_falls, else_falls)
        else:
            after = guard
        left = (test.reactive and has_return(st)) or (then_left and then_falls is not False) or (else_left and else_falls is not False)
        if then_falls is False:
            return (env if else_falls is False else else_env), after, left
        if else_falls is False:
            return then_env, after, left
        return self._merge(test, then_env, else_env, (then_falls, else_falls)), after, left

    def _merge(
        self, test: Test, a: dict[str, Any], b: dict[str, Any], passes: tuple[Formula, Formula]
    ) -> dict[str, Any]:
        if a is b:
            return a
        out: dict[str, Any] = {}
        for name in dict.fromkeys([*a, *b]):
            x, y = a.get(name), b.get(name)
            if x is y:
                out[name] = x
            else:
                cond = Cond(test, x if x is not None else Unset(name), y if y is not None else Unset(name))
                cond.passes = passes
                cond.born = self._seq
                cond.late = self._is_late(x) or self._is_late(y)
                out[name] = cond
        return out

    def _is_late(self, v: Any) -> bool:
        return getattr(v, "late", False)

    def _test(self, node: ast.expr, env: dict[str, Any], late: bool) -> Test:
        reactive = self.expr_reactive(node, env, markup=False)
        after_state = [late]

        def split(n: ast.expr) -> Any:
            if not self.expr_reactive(n, env, markup=False):
                self._seq += 1
                d = Decision(len(self.decisions), "if", n, env, forced=after_state[0], seq=self._seq)
                self.decisions.append(d)
                return ("decided", d)
            if isinstance(n, ast.BoolOp):
                return ("and" if isinstance(n.op, ast.And) else "or", [split(x) for x in n.values])
            if isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.Not):
                return ("not", split(n.operand))
            after_state[0] = True  # `open and admin`: the server stops at open
            return ("state", n, self._truth(n, env, set()))

        return Test(split(node), env, reactive)

    def _check_decisions(self) -> None:
        """A decision the server may have to make where its `if` wasn't reached: the locals it reads must be there,
        with the values the `if` would see."""
        for d in self.decisions:
            if not d.forced or d.expr is None or d.inline:
                continue
            for name, node, _ in self.reader.reads(d.expr):
                if self._is_late(d.env.get(name)):
                    d.problem = self._fail(
                        f"{name} is computed after a return or an if that depends on state, and this condition reads it: "
                        f"the server decides a condition that reads no state, but may not get as far as {name}. Compute "
                        f"{name} before the first of them",
                        node,
                    )
                    break
                if any(n == name and seq > d.seq for n, seq in self._assigned):
                    d.problem = self._fail(
                        f"{name} is assigned again after this condition, which comes after a return or an if that "
                        f"depends on state: the server may decide the condition with the later value. Give the later "
                        f"value another name",
                        node,
                    )
                    break

    def inline_parts(self, node: ast.expr, env: dict[str, Any], hidden: set[str], leaf: Any = None) -> Any:
        """A condition inside an expression (`{secret if admin and open else ""}`) or in a local (`show = admin and
        open`: `leaf` is its value), split like an if's. The browser evaluates it, so it stays as it is: its parts only
        say what the browser can come to read. One the server can't decide as well (it reads a local of the code around
        it, `hidden`, or changes something) counts as state."""
        known = self._known(node, env)
        if known is not None:
            return ("known", known)
        if isinstance(node, ast.BoolOp):
            kind = "and" if isinstance(node.op, ast.And) else "or"
            return (kind, [self.inline_parts(x, env, hidden, leaf) for x in node.values])
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return ("not", self.inline_parts(node.operand, env, hidden, leaf))
        if self.expr_reactive(node, env) or not self._plain(node, env, hidden):
            return ("state", node, self._truth(node, env, hidden, leaf))
        there = leaf if leaf is not None and leaf.stmt is not None and not leaf.late else None
        names = {name: env.get(name) for name, _, _ in self.reader.reads(node)}
        key = (ast.dump(node), id(there), tuple((n, id(v)) for n, v in sorted(names.items(), key=lambda x: x[0])))
        if key not in self._inline:
            d = Decision(len(self.decisions), "if", node, env, forced=True, inline=True)
            self._inline[key] = d
            self.decisions.append(d)
            if there is not None:
                self.made_at.setdefault(id(there.stmt), []).append(d)
        return ("decided", self._inline[key])

    def _truth(
        self, node: ast.expr, env: dict[str, Any], hidden: set[str], leaf: Any = None, steps: list[int] | None = None
    ) -> tuple[Formula, Formula]:
        """The formulas under which a condition that reads state can be true, and false. It is followed through what
        it reads can be (`show = admin and open`, then `if show is not False:`): each end of an and/or, of an `a if c
        else b`, and of an if that assigned the local. What it can't tell is (True, True): either may happen, so what
        both sides read is sent."""
        steps = steps if steps is not None else [0]
        steps[0] += 1
        if steps[0] > self.MAX_PATHS:
            return True, True

        def truth(x: ast.expr) -> tuple[Formula, Formula]:
            parts = self.inline_parts(x, env, hidden, leaf)
            return may_be(parts, True), may_be(parts, False)

        def follow(x: ast.expr, made: Any = leaf) -> tuple[Formula, Formula]:
            if isinstance(x, (ast.BoolOp, ast.UnaryOp, ast.Constant)) or not self.expr_reactive(x, env):
                parts = self.inline_parts(x, env, hidden, made)
                return may_be(parts, True), may_be(parts, False)
            return self._truth(x, env, hidden, made, steps)

        def either(ways: list[tuple[Formula, tuple[Formula, Formula]]]) -> tuple[Formula, Formula]:
            yes: Formula = False
            no: Formula = False
            for when, (t, f) in ways:
                yes, no = f_or(yes, f_and(when, t)), f_or(no, f_and(when, f))
            return yes, no

        def put(n: ast.Name, v: Any) -> tuple[Formula, Formula]:
            """node, with a value of the local in its place."""
            if isinstance(v, Cond):
                return either([(v.guard(True), put(n, v.then)), (v.guard(False), put(n, v.orelse))])
            if isinstance(v, Unset):
                return False, False  # (reading it raises)
            expr = self._moved(v, env, hidden) if isinstance(v, Leaf) else None
            if expr is None:
                return True, True
            new = _replaced(node, n, expr)
            same = all(env.get(name) is v.env.get(name) for name, _, _ in self.reader.reads(new))
            return follow(new, v if same else None)

        if isinstance(node, ast.Name):
            if node.id in hidden:
                return True, True
            v = env.get(node.id)
            if not isinstance(v, (Leaf, Cond)):
                return self._atom(node, env, hidden)
            return self._value_truth(v, True), self._value_truth(v, False)
        if self._called(node, env) in ("bool", "len"):  # (a text or a list is true when it has a length)
            return truth(node.args[0])  # type: ignore[attr-defined]

        inside = list(in_scope(node, into_comps=False))
        for n in inside:
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load) and n.id not in hidden:
                v = env.get(n.id)
                if isinstance(v, (Leaf, Cond)) and self.value_reactive(v):
                    return put(n, v)
        choice = next((n for n in inside if isinstance(n, (ast.IfExp, ast.BoolOp))), None)
        if isinstance(choice, ast.IfExp):
            yes, no = truth(choice.test)
            return either([(yes, follow(_replaced(node, choice, choice.body))), (no, follow(_replaced(node, choice, choice.orelse)))])
        if choice is not None:
            ways: list[tuple[Formula, tuple[Formula, Formula]]] = []
            before: Formula = True
            ends_or = isinstance(choice.op, ast.Or)
            sides = _against(node)
            for x in choice.values[:-1]:
                yes, no = truth(x)
                on, stop = (no, yes) if ends_or else (yes, no)
                # What ends an `or` is true, so neither False nor None; what ends an `and` isn't True. A bool is the other
                if sides is not None and sides[0] is choice and (not sides[1] if ends_or else sides[1] is True):
                    outcome: tuple[Formula, Formula] = (False, True) if sides[2] else (True, False)
                else:
                    end = _at(ast.Constant(value=ends_or), x) if self._is_bool(x, env) else x
                    outcome = follow(_replaced(node, choice, end))
                ways.append((f_and(before, stop), outcome))
                before = f_and(before, on)
            return either([*ways, (before, follow(_replaced(node, choice, choice.values[-1])))])
        return self._compared(node, env, hidden, truth)

    def _compared(
        self,
        node: ast.expr,
        env: dict[str, Any],
        hidden: set[str],
        truth: Callable[[ast.expr], tuple[Formula, Formula]],
    ) -> tuple[Formula, Formula]:
        """`x is True`, `x != False`, `None is x`, `x > 0`, ... where x reads state itself."""
        sides = _against(node)
        if sides is not None:
            x, wanted, equal = sides
            if wanted is None and self._never_none(x, env):
                return (False, True) if equal else (True, False)
            if wanted is not None and self._is_bool(x, env):
                t = truth(x)
                return t if wanted is equal else (t[1], t[0])
        asked = _asks_length(node)
        if asked is not None and self._called(asked[0], env) == "len":
            t = truth(asked[0])
            return t if asked[1] else (t[1], t[0])
        yes, no = self._atom(node, env, hidden)
        # `x is None` or `x > 0` also says whether x itself is true (but `x != 1` doesn't)
        said = _says(node)
        if said is not None:
            x, when, is_true = said
            t = truth(x)[0 if is_true else 1]
            yes, no = (f_and(yes, t), no) if when else (yes, f_and(no, t))
        return yes, no

    def _atom(self, node: ast.expr, env: dict[str, Any], hidden: set[str]) -> tuple[Formula, Formula]:
        """The formulas under which a condition on state that can't be split is true, and false. The same code that
        reads the same values is the same condition; `n != 0` is `not (n == 0)`, and `n <= 0` is `not (n > 0)`."""
        names = {name: env.get(name) for name, _, _ in self.reader.reads(node)}
        if hidden & names.keys() or not self._repeats(node, env, frozenset()):
            return True, True
        node, flipped = _positive(node)
        key = (ast.dump(node), tuple(sorted((name, id(v)) for name, v in names.items())))
        k = self._atoms.setdefault(key, -1 - len(self._atoms))
        yes, no = f_lit(k, True), f_lit(k, False)
        return (no, yes) if flipped else (yes, no)

    def _repeats(self, node: ast.AST, env: dict[str, Any], own: frozenset[str], seen: tuple[str, ...] = ()) -> bool:
        """Whether code gives the same result when it runs again with the same values: it calls nothing but helpers of
        this file, builtins and methods that only look, and reads nothing of the browser (Date, Math.random())."""
        for n in ast.walk(node):
            if isinstance(n, (ast.NamedExpr, ast.Await, ast.Yield, ast.YieldFrom, ast.Global, ast.Nonlocal)):
                return False
            if jsx_id(n) is not None:
                return False
            if isinstance(n, ast.Attribute) and not isinstance(n.ctx, ast.Load) or isinstance(n, ast.Subscript) and not isinstance(n.ctx, ast.Load):
                return False
            if isinstance(n, ast.Call) and not isinstance(n.func, (ast.Name, ast.Attribute)):
                return False
            if isinstance(n, ast.Attribute) and n.attr in MUTATING_METHODS:
                return False
            if not isinstance(n, ast.Name) or n.id in own:
                continue
            v = env.get(n.id)
            if v is None and n.id in self._helpers:
                if n.id in seen:
                    continue
                fn = self._helpers[n.id]
                if not self._repeats_fn(fn, {}, (*seen, n.id)):
                    return False
            elif v is None and n.id in _OF_THE_BROWSER:
                return False
            elif isinstance(v, Base) and v.kind != "prop" and v.kind != "state":
                if n.id not in seen and (v.node is None or not self._repeats_fn(v.node, env, (*seen, n.id))):
                    return False
        return True

    def _repeats_fn(self, fn: Any, env: dict[str, Any], seen: tuple[str, ...]) -> bool:
        a = fn.args
        own = {x.arg for x in (*a.posonlyargs, *a.args, *a.kwonlyargs, a.vararg, a.kwarg) if x is not None}
        body = fn.body if isinstance(fn.body, list) else [fn.body]
        own |= {n.id for x in body for n in ast.walk(x) if isinstance(n, ast.Name) and not isinstance(n.ctx, ast.Load)}
        return all(self._repeats(x, env, frozenset(own), seen) for x in body)

    def _called(self, node: ast.AST, env: dict[str, Any]) -> str | None:
        """The builtin a call is of, when it is one of these."""
        f = node.func if isinstance(node, ast.Call) else None
        if isinstance(f, ast.Name) and f.id in ("bool", "any", "all", "len") and f.id not in env and len(node.args) == 1:  # type: ignore[attr-defined]
            return f.id
        return None

    def _is_bool(self, x: ast.AST, env: dict[str, Any]) -> bool:
        """Whether an expression can only be True or False."""
        if isinstance(x, ast.Constant):
            return isinstance(x.value, bool)
        if isinstance(x, ast.BoolOp):
            return all(self._is_bool(v, env) for v in x.values)
        if isinstance(x, ast.IfExp):
            return self._is_bool(x.body, env) and self._is_bool(x.orelse, env)
        not_ = isinstance(x, ast.UnaryOp) and isinstance(x.op, ast.Not)
        return not_ or isinstance(x, ast.Compare) or self._called(x, env) in ("bool", "any", "all")

    def _never_none(self, x: ast.AST, env: dict[str, Any]) -> bool:
        if isinstance(x, ast.Constant):
            return x.value is not None
        made = (ast.Compare, ast.UnaryOp, ast.BinOp, ast.JoinedStr, ast.List, ast.Tuple, ast.Dict, ast.Set, ast.Lambda, *_COMPS)
        return isinstance(x, made) or jsx_id(x) is not None or self._called(x, env) is not None

    def _known(self, node: ast.expr, env: dict[str, Any]) -> bool | None:
        """What a condition is whoever asks: `None is not None`, `"a" == "b"`, `[...] is None`."""
        if isinstance(node, ast.Constant):
            return bool(node.value)
        sides = _against(node)
        if sides is not None and sides[1] is None and self._never_none(sides[0], env):
            return not sides[2]
        if isinstance(node, ast.Compare) and all(isinstance(x, ast.Constant) for x in (node.left, *node.comparators)):
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")  # ("a" is None)
                    return bool(eval(compile(ast.Expression(body=_at(node, node)), "<condition>", "eval"), {"__builtins__": {}}))
            except Exception:
                return None
        return None

    def _moved(self, v: Leaf, env: dict[str, Any], hidden: set[str]) -> ast.expr | None:
        """The expression of a local's value as it can stand where the locals are env: one that changed since is
        written out."""
        expr: ast.expr = v.expr  # type: ignore[assignment]
        for name, n, _ in list(self.reader.reads(v.expr)):
            old = v.env.get(name)
            if name in hidden:
                return None
            if old is not env.get(name):
                inner = self._moved(old, env, hidden) if isinstance(old, Leaf) else None
                if inner is None:
                    return None
                expr = _replaced(expr, n, inner)
        return expr

    def _value_truth(self, v: Any, outcome: bool) -> Formula:
        if not isinstance(v, (Leaf, Cond)):
            return True
        if (v, outcome) not in self._truths:
            if isinstance(v, Leaf):
                out = may_be(self.inline_parts(v.expr, v.env, set(), v), outcome)  # type: ignore[arg-type]
            else:
                then, orelse = self._value_truth(v.then, outcome), self._value_truth(v.orelse, outcome)
                out = f_or(f_and(v.guard(True), then), f_and(v.guard(False), orelse))
            self._truths[(v, outcome)] = out
        return self._truths[(v, outcome)]

    def _plain(self, node: ast.AST, env: dict[str, Any], hidden: set[str]) -> bool:
        """Whether the server can evaluate code of the browser's once more: a call is of a helper or a builtin that
        works in the browser too (or the component doesn't compile)."""
        for n in ast.walk(node):
            if isinstance(n, ast.Call):
                f = n.func
                if not isinstance(f, ast.Name) and not (isinstance(f, ast.Attribute) and f.attr not in MUTATING_METHODS):
                    return False
            elif isinstance(n, (ast.NamedExpr, ast.Await, ast.Yield, ast.YieldFrom)):
                return False
            if jsx_id(n) is not None:
                return False
        for name, _, _ in self.reader.reads(node):
            v = env.get(name)
            if name in hidden or self._is_late(v):
                return False
            if isinstance(v, Base) and v.kind == "handler" and not (v.node is not None and self._plain(v.node, {**env, name: None}, hidden)):
                return False
        return True

    def unsure(self, d: Decision) -> bool:
        """Whether the server may decide an inline one with other values than the browser: a local it reads is
        assigned again, and the decision isn't made where the value is."""
        if not d.inline or d.expr is None or any(d in made for made in self.made_at.values()):
            return False
        born = {name: getattr(d.env.get(name), "born", 0) for name, _, _ in self.reader.reads(d.expr)}
        return any(name in born and seq > born[name] for name, seq in self._assigned)

    # --- what can't be followed ---

    def _opaque(self, st: ast.stmt, env: dict[str, Any], late: bool) -> dict[str, Any]:
        return self._effects(st, env, late)

    def _compound(
        self, st: ast.stmt, env: dict[str, Any], guard: Formula, late: bool
    ) -> tuple[dict[str, Any], Formula]:
        """A loop, with, try or match: not followed, but whether it returned is known if no state decides it."""
        out = self._effects(st, env, late)
        returns = [n for n in in_scope(st) if isinstance(n, ast.Return)]
        for n in in_scope(st):
            if isinstance(n, ast.stmt) and n is not st:
                self.envs[id(n)] = out
                self.guards[id(n)] = guard
        if not returns:
            return out, guard
        self._returns.extend(returns)
        if late or self._control_reactive(st, out):
            self._unfollowed[id(st)] = returns[0]
            return out, guard
        for r in returns:
            self.guards[id(r)] = f_and(guard, self._mark(r, "at"))
            self.in_place_returns.add(id(r))
        return out, f_and(guard, self._mark(st, "passed"))

    def _mark(self, st: ast.stmt, kind: str) -> Formula:
        d = Decision(len(self.decisions), kind)
        self.decisions.append(d)
        self.marks[id(st)] = d
        return f_lit(d.id, True)

    def _control_reactive(self, st: ast.stmt, env: dict[str, Any]) -> bool:
        """Whether state can decide if, or what, a compound statement returns."""

        def reads(n: ast.AST) -> bool:
            if isinstance(n, (ast.Lambda, *_DEFS)):
                return False
            if isinstance(n, ast.expr):
                return self.expr_reactive(n, env, markup=False)
            return any(reads(c) for c in ast.iter_child_nodes(n))

        return reads(st)

    def _effects(self, st: ast.stmt, env: dict[str, Any], late: bool) -> dict[str, Any]:
        """The locals after a statement that isn't followed: those it changes are Opaque."""
        found: list[tuple[str, ast.AST, str, list[ast.AST], bool]] = []  # (name, node, why, what it depends on, in a loop)
        escapes: list[ast.AST] = []  # what decides a break, a continue or a return

        def note(name: str, node: ast.AST, why: str, deps: list[ast.AST], loop: bool) -> None:
            found.append((name, node, why, deps, loop))

        def expressions(n: ast.AST, why: str, ctl: list[ast.AST], loop: bool) -> None:
            for x in in_scope(n):
                if isinstance(x, ast.NamedExpr):
                    note(x.target.id, x, why or "it is assigned with := inside an expression", [x.value, *ctl], loop)
                elif isinstance(x, ast.Call):
                    kind = page_call(x)
                    if kind in PAGE_EFFECTS and x.args:
                        where = why or "it is part of a larger expression"
                        note(f"${kind}", x, where, [*x.args, *ctl], loop)
                    elif isinstance(x.func, ast.Attribute) and x.func.attr in MUTATING_METHODS:
                        name = root_name(x.func.value)
                        if name is not None:
                            deps = [*x.args, *(kw.value for kw in x.keywords), *ctl]
                            note(name, x, why or f".{x.func.attr}() changes it in place", deps, loop)

        def target(t: ast.AST, deps: list[ast.AST], why: str, loop: bool) -> None:
            if isinstance(t, ast.Name):
                note(t.id, t, why or "it is unpacked from a value", deps, loop)
            elif isinstance(t, (ast.Tuple, ast.List)):
                for el in t.elts:
                    target(el, deps, why, loop)
            elif isinstance(t, ast.Starred):
                target(t.value, deps, why, loop)
            elif isinstance(t, (ast.Subscript, ast.Attribute)):
                name = root_name(t)
                if name is not None:
                    extra = [t.slice] if isinstance(t, ast.Subscript) else []
                    note(name, t, why or "an item or attribute of it is assigned", [*deps, *extra], loop)

        def visit(s: ast.stmt, why: str, ctl: list[ast.AST], loop: bool) -> None:
            if isinstance(s, _DEFS):
                what = "class" if isinstance(s, ast.ClassDef) else "def"
                note(s.name, s, why or f"it is a {what} inside an if", list(ctl), loop)
                return
            if isinstance(s, (ast.Import, ast.ImportFrom)):
                for name, n in stored_names([s]):
                    note(name, n, why or "it is imported", list(ctl), loop)
                return
            if isinstance(s, (ast.Break, ast.Continue, ast.Return, ast.Raise)):
                escapes.extend(ctl)
            if isinstance(s, ast.Assign):
                for t in s.targets:
                    target(t, [s.value, *ctl], why, loop)
                expressions(s.value, why, ctl, loop)
            elif isinstance(s, ast.AnnAssign):
                if s.value is not None:
                    target(s.target, [s.value, *ctl], why, loop)
                    expressions(s.value, why, ctl, loop)
            elif isinstance(s, ast.AugAssign):
                target(s.target, [s.value, *ctl], why or f"it is changed with {operator(s)}=", loop)
                expressions(s.value, why, ctl, loop)
            elif isinstance(s, ast.Delete):
                for t in s.targets:
                    target(t, list(ctl), why or "it is deleted", loop)
            elif isinstance(s, _LOOPS):
                why = why or "it is changed in a loop"
                header = s.test if isinstance(s, ast.While) else s.iter
                if not isinstance(s, ast.While):
                    target(s.target, [s.iter, *ctl], why, True)
                expressions(header, why, ctl, True)
                for body in _bodies(s):
                    for x in body:
                        visit(x, why, [header, *ctl], True)
            elif isinstance(s, (ast.With, ast.AsyncWith)):
                why = why or "it is assigned in a with block"
                for item in s.items:
                    expressions(item.context_expr, why, ctl, loop)
                    if item.optional_vars is not None:
                        target(item.optional_vars, [item.context_expr, *ctl], why, loop)
                for x in s.body:
                    visit(x, why, ctl, loop)
            elif isinstance(s, _TRY):
                why = why or "it is assigned in a try block"
                # What the try computes decides which except runs
                tried = [n.value for b in s.body for n in in_scope(b) if isinstance(n, (ast.Assign, ast.Expr))]
                for x in (*s.body, *s.orelse, *s.finalbody):
                    visit(x, why, ctl, loop)
                for h in s.handlers:
                    if h.name:
                        note(h.name, h, why, [*tried, *ctl], loop)
                    for x in h.body:
                        visit(x, why, [*tried, *ctl], loop)
            elif isinstance(s, ast.Match):
                why = why or "it is assigned in a match that takes its value apart"
                expressions(s.subject, why, ctl, loop)
                for case in s.cases:
                    for name, n in stored_names([ast.Match(subject=ast.Constant(value=None), cases=[
                        ast.match_case(pattern=case.pattern, guard=case.guard, body=[])])]):
                        note(name, n, why, [s.subject, *ctl], loop)
                    guards = [case.guard] if case.guard is not None else []
                    for x in case.body:
                        visit(x, why, [s.subject, *guards, *ctl], loop)
            elif isinstance(s, ast.If):
                expressions(s.test, why, ctl, loop)
                for x in (*s.body, *s.orelse):
                    visit(x, why, [s.test, *ctl], loop)
            else:
                for child in ast.iter_child_nodes(s):
                    if isinstance(child, ast.expr):
                        expressions(child, why, ctl, loop)

        visit(st, "", [], False)
        if not found:
            return env

        changed: set[str] = set()

        def depends(node: ast.AST, loop: bool) -> bool:
            # (markup made once stays in place and keeps its own bindings; made in a loop, it can't)
            if any(n in changed for n, _, _ in self.reader.reads(node, markup=loop)):
                return True
            if not loop:
                return self.expr_reactive(node, env, markup=False)
            return any(self.value_reactive(env.get(n)) for n, _, _ in self.reader.reads(node, markup=True)) or (
                self.expr_reactive(node, env, markup=False)
            )

        while True:
            before = len(changed)
            escaped = any(depends(n, False) for n in escapes)
            for name, _, _, deps, loop in found:
                if name not in changed and ((loop and escaped) or any(depends(n, loop) for n in deps)):
                    changed.add(name)
            if len(changed) == before:
                break

        out = env
        for name, node, why, _, _ in found:
            if name[0] == "$":
                out = self._page_effect_lost(out, name[1:], node, why, name in changed, late)
                continue
            old = env.get(name)
            in_place = isinstance(node, (ast.Call, ast.Subscript, ast.Attribute))
            if in_place and (old is None or isinstance(old, Base)):
                # A module's name, state (what it holds is sent as it is), or a prop: changed before it is sent
                if old is None or old.kind != "prop" or name not in changed:
                    continue
            if isinstance(old, Base) and old.kind == "handler" and in_place:
                continue
            if out.get(name) is not old and isinstance(out.get(name), Opaque):
                continue  # (its first change says enough)
            replaced = isinstance(st, (ast.Assign, ast.Import, ast.ImportFrom, *_DEFS)) and not in_place
            reactive = name in changed or (not replaced and self.value_reactive(old))
            out = self._set(out, name, Opaque(f"{name} depends on state, but {why}, which the browser can't follow. "
                                              + self._fix(name, st, node), node, reactive), late)
        return out

    def _page_effect_lost(
        self, env: dict[str, Any], kind: str, node: ast.AST, why: str, reactive: bool, late: bool
    ) -> dict[str, Any]:
        name = "$title"
        if kind != "title":
            name = f"${kind}{len(self._head_calls)}"
            self._head_calls.append((name, kind, node.lineno))  # type: ignore[attr-defined]
        message = (
            f"Page.{kind}() depends on state here, but {why}, which the browser can't follow. Call it in a statement of "
            "its own, at the top level of the component or in the branches of an if/else"
        )
        return self._set(env, name, Opaque(message, node, reactive, page=True), late)

    @staticmethod
    def _fix(name: str, st: ast.stmt, node: ast.AST) -> str:
        if isinstance(st, ast.AugAssign) and isinstance(st.target, ast.Name):
            return f"Assign it with =: {name} = {name} {operator(st)} ..."
        if isinstance(st, _LOOPS):
            return (
                f"Compute it in one expression ({name} = [... for ... in ...], sum(...), \"\".join(...)), or assign it "
                "with = in the branches of an if/else"
            )
        if isinstance(st, ast.Match):
            return "Match on plain values (case \"a\" | \"b\":), or use if/elif/else"
        if isinstance(st, _DEFS):
            return "Define it at the top level of the component"
        if isinstance(node, ast.Call):
            return f"Assign a new value with = instead ({name} = {name} + [...], {name} = sorted({name}))"
        return f"Assign it with = in a statement of its own, or in the branches of an if/else: {name} = ..."

    # --- what the component returns ---

    def _build_root(self, body: list[ast.stmt]) -> None:
        size = [0]
        reactive = [False]
        unfollowed: list[ast.AST] = []

        def build(stmts: list[ast.stmt]) -> Any:
            size[0] += 1
            if size[0] > self.MAX_PATHS:
                return None
            for i, st in enumerate(stmts):
                if isinstance(st, ast.Raise):
                    return Halt()
                if not has_return(st):
                    continue
                if isinstance(st, ast.Return):
                    env = self.env_at(st)
                    if st.value is None:
                        return Leaf(_at(ast.Constant(value=None), st), env, st)
                    reactive[0] = reactive[0] or self.expr_reactive(st.value, env, markup=False)
                    return Leaf(st.value, env, st)
                rest = stmts[i + 1 :]
                if isinstance(st, ast.If):
                    test = self.tests.get(id(st))
                    if test is None:  # (after a return: never reached)
                        continue
                    reactive[0] = reactive[0] or test.reactive
                    return Cond(test, build([*st.body, *rest]), build([*st.orelse, *rest]))
                if id(st) in self._unfollowed:
                    unfollowed.append(self._unfollowed[id(st)])
                    continue
                mark = self.marks.get(id(st))
                if mark is None:
                    continue
                inner = Leaf(_at(ast.Constant(value=None), st), self.env_at(next(n for n in in_scope(st) if isinstance(n, ast.Return))), None)
                return Cond(Test(("decided", mark), {}, False), build(rest), inner)
            return Leaf(ast.Constant(value=None), self.final, None)

        tree = build(body)
        if unfollowed:
            raise self._fail(
                "what this component returns depends on state, so the browser renders it, but this return is inside a "
                "loop, a with, a try or a match that the browser can't follow. Choose what to return with if/elif/else",
                unfollowed[0],
            )
        if size[0] > self.MAX_PATHS:
            if not reactive[0] and not any(self.value_reactive(self.final.get(name)) for name, _, _ in self._head_calls):
                return
            raise self._fail(
                f"{self._name} has too many ways to return, and they depend on state. Compute what differs in locals "
                "first, and return once",
                self._returns[0],
            )
        for name, kind, line in self._head_calls:
            page = self._page_tree(tree, name)
            if page is not None and self.value_reactive(page):
                self.pages.append(PageTree(kind, page, line))
        self.pages.sort(key=lambda p: p.line)
        if reactive[0]:
            self.root = tree

    def _page_tree(self, tree: Any, name: str) -> Any:
        """What a Page call gives for each way the component returns, in one tree; None where it isn't called."""
        if isinstance(tree, Cond):
            then, orelse = self._page_tree(tree.then, name), self._page_tree(tree.orelse, name)
            return then if then is orelse else Cond(tree.test, then, orelse)
        return tree.env.get(name) if isinstance(tree, Leaf) else None

    # --- markup the browser renders ---

    def _promote(self, def_node: ast.FunctionDef) -> None:
        """Markup kept in a local (`panel = <p>{n}</p>`) updates in place where it is shown. Read by code that the
        browser renders again (`{panel if open else None}`, a return that depends on state), it is rendered there
        instead: such statements are `promoted`, and the server writes their markup without bindings."""
        assigned = [
            st
            for st in self._all_statements(def_node.body)
            if isinstance(st, (ast.Assign, ast.Expr)) and self.reader.has_jsx(st.value)
        ]
        while True:
            before = len(self.promoted)
            seen: set[int] = set()

            def mark(v: Any) -> None:
                if v is None or id(v) in seen:
                    return
                seen.add(id(v))
                if isinstance(v, Leaf):
                    if v.stmt is not None and not isinstance(v.stmt, ast.Return) and self.reader.has_jsx(v.expr):
                        self.promoted.add(id(v.stmt))
                    render(v.expr, v.env)
                elif isinstance(v, Cond):
                    mark(v.then)
                    mark(v.orelse)

            def render(node: ast.AST, env: dict[str, Any]) -> None:
                for name, _, _ in self.reader.reads(node, markup=True, handlers=True):
                    mark(env.get(name))

            def in_place(node: ast.AST, env: dict[str, Any]) -> None:
                for jid in (jsx_id(n) for n in in_scope(node)):
                    if jid is not None:
                        for name, code, _ in self.reader.jsx_code(self.reader.node(jid)):
                            if (name is not None and is_event(name)) or self.expr_reactive(code, env):
                                render(code, env)

            for r in self._returns:
                if r.value is None:
                    continue
                env = self.env_at(r)
                if self.root is not None and id(r) not in self.in_place_returns:
                    render(r.value, env)
                else:
                    in_place(r.value, env)
            for p in self.pages:
                mark(p.tree)
            for st in assigned:
                if id(st) not in self.promoted:
                    in_place(st.value, self.env_at(st))
            if len(self.promoted) == before:
                return
            self._epoch += 1

    def _all_statements(self, stmts: list[ast.stmt]) -> Iterator[ast.stmt]:
        for st in stmts:
            yield st
            if not isinstance(st, _DEFS):
                for body in _bodies(st):
                    yield from self._all_statements(body)

    def shown_when(self, st: ast.stmt) -> Formula:
        """The decisions under which markup a statement keeps in a local is on the page: those of the returns that
        read the local, when it can be followed there."""
        own = self.guard_at(st)
        out: Formula = False
        for r in self._returns:
            if r.value is not None and self._reaches(r.value, self.env_at(r), st, set()):
                out = f_or(out, self.guard_at(r))
        return f_and(own, out)

    def _reaches(self, node: ast.AST, env: dict[str, Any], st: ast.stmt, seen: set[int]) -> bool:
        def value(v: Any) -> bool:
            if v is None or id(v) in seen:
                return False
            seen.add(id(v))
            if isinstance(v, Cond):
                return value(v.then) or value(v.orelse)
            if isinstance(v, Opaque):
                return True
            if isinstance(v, Base):
                return v.node is not None and self._reaches(v.node, env, st, seen)
            return isinstance(v, Leaf) and (v.stmt is st or self._reaches(v.expr, v.env, st, seen))

        return any(value(env.get(n)) for n, _, _ in self.reader.reads(node, markup=True, handlers=True))
