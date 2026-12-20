"""Transpiles Python AST nodes (expressions, event handlers, pure helpers, reactive JSX blocks)
into minimal, readable JavaScript that runs on Lyn's modular browser runtime.

Key guarantees:
- Zero `async`/`await` in `.lynpy`: calls to server functions automatically emit
  `await __lyn.callServer(...)` and set `needs_async = True` on the enclosing handler.
- Idiomatic Python built-ins, comprehensions, f-strings, slicing, and methods emit
  `__pe.py.<fn>(...)` and record each helper in `used_py` for per-page tree-shaking.
- Nothing is emitted that the browser can't run as Python would: a construct, name or call it can't translate is a
  CompileError at its file and line (`lynpy check`, `compile` and `serve` all report it), never JS that throws a
  ReferenceError or does something else.
- Python's scoping: a function's locals are declared once at its top (`let a, b;`), so a name assigned in an
  `if`, a loop or a `try` is still there after it. A local whose name means something in JavaScript or to the
  runtime (`new`, `default`, `this`, `s`, `p`, `e`, `document`, `__x`, ...) is renamed (`$new`): `$` can't start a
  Python name, so a renamed local never meets another name.
"""

from __future__ import annotations

import ast
import contextlib
import html as _html
import json
import math
import re
from dataclasses import dataclass
from typing import Any, Callable

from ..errors import CompileError
from .flow import Base, Cond, Flow, Formula, Halt, Leaf, Opaque, Unset, f_and, f_decided, f_lit, f_or, f_ways, may_be, jsx_id
from .jsx_ast import VOID_TAGS, ComponentNode, ElementNode, ExprNode, FragmentNode, TextNode
from .source_map import END, mark

EVENT_ATTR_RE = re.compile(r"^on[A-Z]")
# A key a JS object files among its integer keys, ahead of the others, in ascending order
_JS_INDEX_KEY_RE = re.compile(r"^(0|[1-9][0-9]*)$")


def _is_js_index_key(k: str) -> bool:
    return bool(_JS_INDEX_KEY_RE.match(k)) and int(k) < 4294967295


def _literal_dict_keys(node: ast.Dict) -> list[str] | None:
    """The keys of a dict display, as the strings they are in the browser, when a JS object literal keeps them in
    their Python order: every key a str or int constant, none twice, and any integer-like ones first, ascending.
    None otherwise (computed keys, **spread, True/1.5 keys, or keys JS would reorder)."""
    keys: list[str] = []
    last_index = -1
    seen_other = False
    for k in node.keys:
        if not isinstance(k, ast.Constant) or isinstance(k.value, bool) or not isinstance(k.value, (str, int)):
            return None
        key = str(k.value)
        if key in keys or key == "__proto__":  # (in a JS object literal, __proto__ sets the prototype)
            return None
        if _is_js_index_key(key):
            if seen_other or int(key) <= last_index:
                return None
            last_index = int(key)
        else:
            seen_other = True
        keys.append(key)
    return keys


# Python methods the browser has: name -> (py.js helper, the parameters after the receiver, by name, in order).
# A call may give them by position or by keyword; more than these is a compile error.
METHODS: dict[str, tuple[str, tuple[str, ...]]] = {
    "upper": ("upper", ()),
    "lower": ("lower", ()),
    "casefold": ("casefold", ()),
    "swapcase": ("swapcase", ()),
    "capitalize": ("capitalize", ()),
    "title": ("title", ()),
    "strip": ("strip", ("chars",)),
    "lstrip": ("lstrip", ("chars",)),
    "rstrip": ("rstrip", ("chars",)),
    "startswith": ("startswith", ("prefix",)),
    "endswith": ("endswith", ("suffix",)),
    "split": ("split", ("sep", "maxsplit")),
    "rsplit": ("rsplit", ("sep", "maxsplit")),
    "splitlines": ("splitlines", ("keepends",)),
    "partition": ("partition", ("sep",)),
    "rpartition": ("rpartition", ("sep",)),
    "join": ("join", ("iterable",)),
    "replace": ("replace", ("old", "new", "count")),
    "find": ("find", ("sub", "start", "end")),
    "rfind": ("rfind", ("sub", "start", "end")),
    "rindex": ("rindex", ("sub", "start", "end")),
    "index": ("index", ("value", "start", "end")),
    "count": ("count", ("sub",)),
    "isdigit": ("isdigit", ()),
    "isdecimal": ("isdecimal", ()),
    "isnumeric": ("isnumeric", ()),
    "isalpha": ("isalpha", ()),
    "isalnum": ("isalnum", ()),
    "isspace": ("isspace", ()),
    "isupper": ("isupper", ()),
    "islower": ("islower", ()),
    "ljust": ("ljust", ("width", "fillchar")),
    "rjust": ("rjust", ("width", "fillchar")),
    "center": ("center", ("width", "fillchar")),
    "zfill": ("zfill", ("width",)),
    "removeprefix": ("removeprefix", ("prefix",)),
    "removesuffix": ("removesuffix", ("suffix",)),
    "get": ("get", ("key", "default")),
    "keys": ("keys", ()),
    "values": ("values", ()),
    "items": ("items", ()),
    "update": ("update", ("other",)),
    "setdefault": ("setdefault", ("key", "default")),
    "pop": ("pop", ("key", "default")),
    "append": ("append", ("item",)),
    "extend": ("extend", ("items",)),
    "insert": ("insert", ("index", "item")),
    "remove": ("remove", ("item",)),
    "clear": ("clear", ()),
    "copy": ("copy", ()),
    "reverse": ("reverse", ()),
}
# Kept for callers that only want the names
METHOD_MAP: dict[str, str] = {name: helper for name, (helper, _) in METHODS.items()}

# Python methods of str, list, dict, set, int and float that the browser doesn't have. Called on a value that isn't a
# DOM object, they are a compile error (as JS they would be a TypeError, or a JS method of the same name).
PYTHON_ONLY_METHODS: frozenset[str] = frozenset(
    {
        "encode", "decode", "expandtabs", "translate", "maketrans", "format_map", "isidentifier", "isprintable",
        "isascii", "istitle", "popitem", "fromkeys", "add", "discard", "union", "intersection", "difference",
        "symmetric_difference", "issubset", "issuperset", "isdisjoint", "intersection_update", "difference_update",
        "bit_length", "bit_count", "is_integer", "as_integer_ratio", "conjugate", "to_bytes", "from_bytes",
    }
)

BUILTIN_MAP: dict[str, str] = {
    "len": "len",
    "str": "str",
    "int": "int",
    "float": "float",
    "bool": "bool",
    "abs": "abs",
    "round": "round",
    "min": "min",
    "max": "max",
    "sum": "sum",
    "any": "any",
    "all": "all",
    "range": "range",
    "enumerate": "enumerate",
    "zip": "zip",
    "sorted": "sorted",
    "reversed": "reversed",
    "list": "list",
    "tuple": "list",
    "set": "set",
    "dict": "dict",
    "map": "map",
    "filter": "filter",
    "format": "fmt",
    "repr": "repr",
    "ascii": "ascii",
    "chr": "chr",
    "ord": "ord",
    "z_index": "z_index",
    "z_index_next": "z_index_next",
    "z_index_release": "z_index_release",
    "is_allowed": "is_allowed",
    "isAllowed": "is_allowed",
}

# Builtins whose parameters may be given by keyword: their positional names, in order
BUILTIN_PARAMS: dict[str, tuple[str, ...]] = {
    "enumerate": ("iterable", "start"),
    "sum": ("iterable", "start"),
    "round": ("number", "ndigits"),
    "int": ("x", "base"),
    "format": ("value", "format_spec"),
}

# Python's builtin exception classes the browser knows (py.exc / py.exc_match), for raise, except and isinstance
EXCEPTIONS: frozenset[str] = frozenset(
    {
        "BaseException", "Exception", "ArithmeticError", "ZeroDivisionError", "OverflowError", "FloatingPointError",
        "LookupError", "KeyError", "IndexError", "ValueError", "UnicodeError", "TypeError", "AttributeError",
        "NameError", "RuntimeError", "RecursionError", "NotImplementedError", "AssertionError", "StopIteration",
    }
)
# What `except` and isinstance() also know: RpcError is what a failed server call raises in a handler
CATCHABLE: frozenset[str] = EXCEPTIONS | {"RpcError"}
# isinstance(v, T): the types it can tell apart in the browser
ISINSTANCE_TYPES: dict[str, str] = {
    "int": "int", "float": "float", "str": "str", "bool": "bool", "list": "list", "tuple": "list", "dict": "dict",
}

BROWSER_GLOBALS: frozenset[str] = frozenset(
    {
        "window",
        "document",
        "navigator",
        "location",
        "history",
        "localStorage",
        "sessionStorage",
        "console",
        "Math",
        "JSON",
        "Date",
        "Array",
        "Object",
        "Number",
        "String",
        "Boolean",
        "RegExp",
        "Promise",
        "URL",
        "URLSearchParams",
        "FormData",
        "File",
        "Blob",
        "Headers",
        "Request",
        "Response",
        "Event",
        "CustomEvent",
        "setTimeout",
        "clearTimeout",
        "setInterval",
        "clearInterval",
        "requestAnimationFrame",
        "fetch",
        "alert",
        "confirm",
        "prompt",
        "encodeURIComponent",
        "decodeURIComponent",
        "parseInt",
        "parseFloat",
    }
)

JS_NEW_CLASSES: frozenset[str] = frozenset(
    {"URL", "URLSearchParams", "FormData", "Date", "RegExp", "Headers", "CustomEvent", "Event", "Blob", "File"}
)

# Words a JS local can't be called, and names the runtime or the browser gives a meaning to in compiled code
JS_RESERVED: frozenset[str] = frozenset(
    (
        "break case catch class const continue debugger default delete do else enum export extends false finally for "
        "function if implements import in instanceof interface let new null package private protected public return "
        "static super switch this throw true try typeof var void while with yield await arguments eval undefined NaN "
        "Infinity globalThis Symbol Error Proxy Reflect queueMicrotask"
    ).split()
)
RUNTIME_NAMES: frozenset[str] = frozenset({"s", "p", "e", "el"})
_RENAMED = JS_RESERVED | RUNTIME_NAMES | BROWSER_GLOBALS | JS_NEW_CLASSES


def js_local(name: str) -> str:
    """The JS name of a Python local: `$new` for a name JS or the runtime would take for something else."""
    return "$" + name if name in _RENAMED or name.startswith("__") else name


def _walk_scope(node: ast.AST):
    """ast.walk, without going into lambdas and nested defs (their own scopes)."""
    todo = [node]
    while todo:
        n = todo.pop()
        yield n
        for child in ast.iter_child_nodes(n):
            if not isinstance(child, (ast.Lambda, ast.FunctionDef, ast.AsyncFunctionDef)):
                todo.append(child)


def arg_names(args: ast.arguments) -> list[str]:
    """Every parameter name of a def or lambda."""
    names = [a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)]
    names += [a.arg for a in (args.vararg, args.kwarg) if a is not None]
    return names


def scope_locals(stmts: list[ast.stmt]) -> list[str]:
    """The names a function body binds (assignments, loop targets, `except ... as`, walrus, nested defs), in
    order, as Python makes them locals of the function, less those declared global or nonlocal."""
    names: dict[str, None] = {}
    outer: set[str] = set()

    def target(t: ast.AST) -> None:
        if isinstance(t, ast.Name):
            names[t.id] = None
        elif isinstance(t, (ast.Tuple, ast.List)):
            for el in t.elts:
                target(el)
        elif isinstance(t, ast.Starred):
            target(t.value)

    def visit(body: list[ast.stmt]) -> None:
        for st in body:
            if isinstance(st, (ast.Global, ast.Nonlocal)):
                outer.update(st.names)
                continue
            if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names[st.name] = None
                continue
            if isinstance(st, ast.Assign):
                for t in st.targets:
                    target(t)
            elif isinstance(st, ast.AugAssign):
                target(st.target)
            elif isinstance(st, ast.AnnAssign) and st.value is not None:
                target(st.target)
            elif isinstance(st, (ast.For, ast.AsyncFor)):
                target(st.target)
            for n in _walk_scope(st):
                if isinstance(n, ast.NamedExpr):
                    target(n.target)
            if isinstance(st, ast.Try):
                for h in st.handlers:
                    if h.name:
                        names[h.name] = None
                    visit(h.body)
            for field in ("body", "orelse", "finalbody"):
                sub = getattr(st, field, None)
                if isinstance(sub, list) and sub and isinstance(sub[0], ast.stmt):
                    visit(sub)

    visit(stmts)
    return [n for n in names if n not in outer]


# A value in the text of a tag, escaped
_HEAD_TEXT_JS = (
    "v == null || v === true || v === false ? '' : "
    "__pe.py.str(v).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/\"/g, '&quot;')"
)


@dataclass
class Place:
    """Where in a component the code being compiled is (see compiler/flow.py): the locals it reads, those its event
    handlers read (they run later), and the server's decisions under which it is on the page."""

    flow: Flow
    env: dict[str, Any]
    handler_env: dict[str, Any]
    guard: Formula = True
    leaf: Any = None  # the local's value (compiler/flow.py) the code is, when it is one


class PyToJs:
    # Locals are computed where they are read: a chain of them, each read twice, doubles with every step
    MAX_VALUES = 5000

    def __init__(
        self,
        jsx_nodes: list[Any] | None = None,
        state_vars: set[str] | None = None,
        marks: bool = False,  # say which line each statement is from (see source_map.py)
        derived_vars: dict[str, ast.AST] | None = None,
        prop_vars: set[str] | None = None,
        local_handlers: dict[str, ast.AST] | None = None,
        call_runners: dict[str, int] | None = None,
        server_fns: set[str] | None = None,
        browser_fns: set[str] | None = None,
        component_names: set[str] | None = None,
        locals_set: set[str] | None = None,
        dom_vars: set[str] | None = None,
        *,
        file: str = "<eval>",
        fn_args: dict[str, ast.arguments] | None = None,
        module_consts: set[str] | None = None,
        unavailable: dict[str, str] | None = None,
        require: Callable[[str, ast.AST], None] | None = None,
        async_ok: bool = True,
        place: Place | None = None,
        server_only: Callable[[str, Any], str | None] | None = None,
        renders: Callable[[str], str | None] | None = None,
        component_keys: dict[str, str] | None = None,
    ) -> None:
        self._component_keys = component_keys or {}  # this file's components, by their names in __pe.comps
        self._place = place
        # Why the browser can't compute a local that doesn't depend on state, and why it can't render a component
        self._server_only = server_only
        self._renders = renders
        # Set in code the browser renders because of an `if`: what it can't render there would vanish
        self._strict = False
        # What the code needs from the page: (kind, name) -> the decisions under which it does. Kinds: prop, state, if
        self.uses: dict[tuple[str, Any], Formula] = {}
        self._values = 0
        self._in_handler = False
        self._head = False
        self._jsx_nodes = jsx_nodes or []
        self._mark: Callable[[ast.AST], str] = mark if marks else lambda node: ""
        self._end = END if marks else ""
        self._state_vars = set(state_vars or ())
        self._derived_vars = dict(derived_vars or {})
        self._prop_vars = set(prop_vars or ())
        self.used_props: set[str] = set()
        self.used_fns: set[str] = set()
        self._local_handlers = dict(local_handlers or {})
        self._call_runners = dict(call_runners or {})
        self._server_fns = set(server_fns or ())
        self._browser_fns = set(browser_fns or ())
        self._component_names = set(component_names or ())
        self.locals: set[str] = set(locals_set or ())
        self._local_aliases: dict[str, str] = {}
        self._dom_vars: set[str] = set(dom_vars or ())
        self.used_py: set[str] = set()
        self.used_modules: set[str] = set()
        self.used_components: dict[str, tuple[int, int]] = {}  # (and where its first tag is)
        self.needs_async: bool = False
        self._file = file
        # Same-file helpers' parameters (keyword arguments, defaults), module constants the browser has
        # (__pe.fn.NAME), and names it can't have, with the reason
        self._fn_args = dict(fn_args or {})
        self._module_consts = set(module_consts or ())
        self._unavailable = dict(unavailable or {})
        self._require = require
        # Whether the code being compiled may wait (a handler, a call() callback): server calls need it
        self._async_ok = async_ok
        self._tmp = 0
        self._exc_stack: list[str] = []
        self._inlining: list[str] = []
        # defs written inside the function being compiled: their parameters, for keyword arguments
        self._local_def_args: dict[str, ast.arguments] = {}

    # --- errors, names, temporaries ---

    def _fail(self, message: str, node: ast.AST | None) -> CompileError:
        line = getattr(node, "lineno", 1) if node is not None else 1
        col = getattr(node, "col_offset", 0) if node is not None else 0
        return CompileError(message, file=self._file, line=line, col=(col or 0) + 1)

    def _parse(self, code: str, line: int) -> ast.expr:
        tree = ast.parse(code, mode="eval")
        ast.increment_lineno(tree, max(0, int(line or 1) - 1))
        return tree.body

    def _new_tmp(self, prefix: str) -> str:
        self._tmp += 1
        return f"__{prefix}{self._tmp}"

    def _use_py(self, name: str) -> None:
        self.used_py.add(name)

    def _local_js(self, name: str) -> str:
        if name in self._local_aliases:
            return self._local_aliases[name]
        return js_local(name)

    def _declare(self, names: list[str]) -> str:
        """Makes names locals of the scope being compiled: `let a, b;` for its top."""
        new = [n for n in names if n not in self._state_vars]
        for n in new:
            self.locals.add(n)
            self._local_aliases.pop(n, None)
        return f"let {', '.join(js_local(n) for n in new)}; " if new else ""

    def _signature(self, args: ast.arguments, node: ast.AST) -> tuple[list[str], str]:
        """The JS parameters of a def or lambda (made locals), and statements for the top of its body. Defaults are
        JS defaults and *args a rest parameter. JS callers pass no keywords, so **kwargs is an empty dict and a
        keyword-only parameter its default (one without a default can't be given: a compile error)."""
        out: list[str] = []
        prelude: list[str] = []
        pos = [*args.posonlyargs, *args.args]
        first_default = len(pos) - len(args.defaults)
        for i, a in enumerate(pos):
            self.locals.add(a.arg)
            self._local_aliases.pop(a.arg, None)
            js = js_local(a.arg)
            if i >= first_default:
                js += f" = {self.emit_expr(args.defaults[i - first_default])}"
            out.append(js)
        if args.vararg:
            self.locals.add(args.vararg.arg)
            self._local_aliases.pop(args.vararg.arg, None)
            out.append("..." + js_local(args.vararg.arg))
        for a, dflt in zip(args.kwonlyargs, args.kw_defaults):
            if dflt is None:
                raise self._fail(f"keyword-only parameter {a.arg} needs a default in browser code", a)
            self.locals.add(a.arg)
            self._local_aliases.pop(a.arg, None)
            prelude.append(f"let {js_local(a.arg)} = {self.emit_expr(dflt)};")
        if args.kwarg:
            self.locals.add(args.kwarg.arg)
            self._local_aliases.pop(args.kwarg.arg, None)
            prelude.append(f"let {js_local(args.kwarg.arg)} = {{}};")
        return out, (" ".join(prelude) + " ") if prelude else ""

    def _params(self, args: ast.arguments, node: ast.AST) -> list[str]:
        """_signature() for a function whose body is an expression (a lambda): no **kwargs or keyword-only ones."""
        params, prelude = self._signature(args, node)
        if prelude:
            raise self._fail("keyword-only parameters and **kwargs aren't supported in a lambda in browser code", node)
        return params

    def _scoped(self):
        """Saves and restores the names in scope around a nested function or comprehension."""
        outer = self

        class _Scope:
            def __enter__(self) -> None:
                self.saved = (set(outer.locals), dict(outer._local_aliases), set(outer._dom_vars), outer._async_ok)

            def __exit__(self, *exc: Any) -> None:
                outer.locals, outer._local_aliases, outer._dom_vars, outer._async_ok = self.saved

        return _Scope()

    # --- the component's locals, followed through its ifs (compiler/flow.py) ---

    def _use(self, kind: str, name: Any) -> None:
        if self._place is not None:
            self.uses[(kind, name)] = f_or(self.uses.get((kind, name), False), f_decided(self._place.guard))

    def _when(self, guard: Formula):
        """Narrows the decisions under which the code compiled inside is on the page."""
        place = self._place
        assert place is not None

        class _When:
            def __enter__(self) -> None:
                self.saved = place.guard
                place.guard = f_and(place.guard, guard)

            def __exit__(self, *exc: Any) -> None:
                place.guard = self.saved

        return _When()

    def _outcome(self, test: ast.expr, outcome: bool) -> Formula:
        """The server's decisions under which a condition inside an expression can come out as `outcome`."""
        if self._place is None or self._in_handler:
            return True  # (a handler asks when it runs)
        hidden = self.locals | set(self._local_aliases)
        return may_be(self._place.flow.inline_parts(test, self._place.env, hidden, self._place.leaf), outcome)

    def _after(self, test: ast.expr, outcome: bool):
        return self._when(self._outcome(test, outcome)) if self._place is not None else contextlib.nullcontext()

    def _with_env(self, env: dict[str, Any], leaf: Any = None):
        """Reads the component's locals as they are in env, whatever the function being compiled has of its own."""
        outer = self
        place = self._place
        assert place is not None

        class _Env:
            def __enter__(self) -> None:
                self.saved = (place.env, place.leaf, outer.locals, outer._local_aliases, outer._dom_vars)
                place.env, place.leaf, outer.locals, outer._local_aliases, outer._dom_vars = env, leaf, set(), {}, set()

            def __exit__(self, *exc: Any) -> None:
                place.env, place.leaf, outer.locals, outer._local_aliases, outer._dom_vars = self.saved

        return _Env()

    def _flow_value(self, name: str) -> Any:
        """The component's local `name` here, when it is one the browser computes or the page holds."""
        if self._place is None or name in self.locals or name in self._local_aliases:
            return None
        v = self._place.env.get(name)
        return None if isinstance(v, Base) and v.kind in ("handler", "runner") else v

    def emit_tree(self, v: Any, leaf: Callable[[Any], str]) -> str:
        """A value of compiler/flow.py as `cond ? a : b`, with `leaf` compiling its ends."""
        if not isinstance(v, Cond):
            return leaf(v)
        test = self.emit_test(v.test)
        with self._when(v.guard(True)):
            then = self.emit_tree(v.then, leaf)
        with self._when(v.guard(False)):
            orelse = self.emit_tree(v.orelse, leaf)
        return f"({test} ? ({then}) : ({orelse}))"

    def emit_test(self, test: Any) -> str:
        """A condition as a JS boolean: what reads no state is the server's answer."""

        def part(t: Any) -> str:
            if t[0] == "decided":
                return self.emit_decision(t[1])
            if t[0] == "state":
                return self.emit_bool(t[1])
            if t[0] == "not":
                return f"(!{part(t[1])})"
            # `a and b`: b is only asked when a is true, so it is only needed on the page then
            out: list[str] = []
            saved = self._place.guard if self._place is not None else True
            for x in t[1]:
                out.append(part(x))
                if self._place is not None:
                    self._place.guard = f_and(self._place.guard, may_be(x, t[0] == "and"))
            if self._place is not None:
                self._place.guard = saved
            return f"({(' && ' if t[0] == 'and' else ' || ').join(out)})"

        with self._with_env(test.env):
            return part(test.parts)

    def emit_bool(self, node: ast.expr) -> str:
        """An expression whose truth is all that counts, as a JS boolean. What reads no state in it is the server's
        answer, also behind a local (`show = user["role"] == "admin" and open`): `user` isn't sent for it."""
        if self._place is not None and not self._in_handler:
            if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
                return f"(!{self.emit_bool(node.operand)})"
            if isinstance(node, ast.BoolOp):
                also = isinstance(node.op, ast.And)
                out: list[str] = []
                with self._when(True):  # (puts the guard back)
                    for x in node.values:
                        out.append(self.emit_bool(x))
                        self._place.guard = f_and(self._place.guard, self._outcome(x, also))
                return f"({(' && ' if also else ' || ').join(out)})"
            flow = self._place.flow
            if isinstance(node, ast.Name):
                v = self._flow_value(node.id)
                if isinstance(v, (Leaf, Cond)) and flow.value_reactive(v):
                    return self._emit_value(node.id, v, node, truth=True)
            parts = flow.inline_parts(node, self._place.env, self.locals | set(self._local_aliases), self._place.leaf)
            if parts[0] == "decided" and not flow.unsure(parts[1]):
                # It must work in the browser all the same (so that the server may evaluate it once more)
                uses, props = dict(self.uses), set(self.used_props)
                self.emit_expr(node)
                self.uses, self.used_props = uses, props
                return self.emit_decision(parts[1])
        self._use_py("bool")
        return f"__pe.py.bool({self.emit_expr(node)})"

    def emit_decision(self, d: Any) -> str:
        if d.problem is not None:
            raise d.problem
        self._use("if", d.id)
        if not d.forced:
            return f"p.$if{d.id}"
        line = getattr(d.expr, "lineno", 1)
        why = json.dumps(f"line {line}: the server failed to decide this condition")
        return f"(p.$if{d.id} ?? __pe.php.raise(new Error({why})))"

    def emit_formula(self, f: Formula) -> str:
        if isinstance(f, bool):
            return "true" if f else "false"
        assert self._place is not None
        ways: list[str] = []
        for way in f_ways(f):
            asked: Formula = True
            parts: list[str] = []
            for k, wanted in way:
                if self._place.flow.unsure(self._place.flow.decisions[k]):
                    continue
                with self._when(asked):
                    js = self.emit_decision(self._place.flow.decisions[k])
                parts.append(js if wanted else f"!{js}")
                asked = f_and(asked, f_lit(k, wanted))
            ways.append(" && ".join(parts) or "true")
        return f"({' || '.join(ways)})"

    def emit_root(self, v: Any) -> str:
        """What a component returns, or a Page call shows, as the tree of its ifs."""
        self._strict = True

        def leaf(x: Any) -> str:
            if x is None or isinstance(x, Unset):
                return "null"
            if isinstance(x, Halt):
                return '__pe.php.raise(new Error("the component raises an exception here"))'
            if isinstance(x, Opaque):
                raise self._fail(x.message, x.node)
            assert self._place is not None
            saved, self._place.handler_env = self._place.handler_env, x.env
            try:
                with self._with_env(x.env, x if isinstance(x, Leaf) else None):
                    return self.emit_expr(x.expr)
            finally:
                self._place.handler_env = saved

        return self.emit_tree(v, leaf)

    def _emit_value(self, name: str, v: Any, node: ast.AST | None, truth: bool = False) -> str:
        """The local `name` of the component, computed where it is read. `truth`: only whether it is true."""
        assert self._place is not None
        if isinstance(v, Base):
            if v.kind == "state":
                self._use("state", name)
                return f"s.{name}"
            if name == "children" and self._strict:
                raise self._fail(
                    "children is markup the server rendered: the browser can't render it again, and this markup is "
                    "rendered by the browser when state changes. Return it from one place, and put the if in the "
                    "markup around it",
                    node,
                )
            self.used_props.add(name)
            self._use("prop", name)
            return f"p.{name}"
        flow = self._place.flow
        if not flow.value_reactive(v):
            reason = self._server_only(name, v) if self._server_only is not None else None
            if reason is not None:
                raise self._fail(reason, node)
        if truth:
            self._use_py("bool")
        strict, self._strict = self._strict, self._strict or isinstance(v, Cond)

        def leaf(x: Any) -> str:
            self._values += 1
            if self._values > self.MAX_VALUES:
                raise self._fail(
                    f"{name} is built from too many conditions: the browser would have to compute it in too many ways. "
                    "Split it into locals that don't read each other",
                    node,
                )
            if isinstance(x, Opaque):
                raise self._fail(x.message, x.node)
            if isinstance(x, Unset):
                return f"__pe.php.raise(new Error({json.dumps(f'{name} has no value here: no branch of its if assigned it')}))"
            if isinstance(x, Leaf):
                with self._with_env(x.env, x):
                    return self.emit_bool(x.expr) if truth else self.emit_expr(x.expr)  # type: ignore[arg-type]
            with self._with_env({name: x}):
                value = self._emit_value(name, x, node)
                return f"__pe.py.bool({value})" if truth else value

        try:
            return f"({self.emit_tree(v, leaf)})"
        except CompileError as e:
            if flow.value_reactive(v) or "state()" in e.raw_message:
                raise
            raise CompileError(
                f"{e.raw_message}. Keep the value in state() ({name} = state(...)): the page then holds it, and the "
                "browser doesn't compute it",
                file=e.file,
                line=e.line,
                col=e.col,
            ) from e
        finally:
            self._strict = strict

    def _emit_chosen_handler(self, v: Any, default_param: str, node: ast.AST | None) -> str:
        """A handler an if chose (`save = lambda: ...` in its branches): the one that applies when it is called."""

        def leaf(x: Any) -> str:
            if isinstance(x, Opaque):
                raise self._fail(x.message, x.node)
            if x is None or isinstance(x, Unset) or (isinstance(x, Leaf) and isinstance(x.expr, ast.Constant)):
                return "() => {}"
            if isinstance(x, Base):
                return f"() => {{ {self.emit_expr(node)}; }}"
            with self._with_env(x.env, x if isinstance(x, Leaf) else None):
                return self.emit_handler_fn(x.expr, default_param)["code"]

        return f"(s, p, {default_param}) => ({self.emit_tree(v, leaf)})(s, p, {default_param})"

    # --- expressions ---

    def emit_expr(self, node: ast.AST | None) -> str:
        if node is None:
            return "null"

        if isinstance(node, ast.Expression):
            return self.emit_expr(node.body)

        if isinstance(node, ast.Constant):
            v = node.value
            if v is None:
                return "null"
            if v is True:
                return "true"
            if v is False:
                return "false"
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                if isinstance(v, float) and math.isinf(v):
                    return "Infinity"
                return repr(v)
            if isinstance(v, str):
                return json.dumps(v)
            raise self._fail(f"{type(v).__name__} literals aren't supported in browser code", node)

        if isinstance(node, ast.JoinedStr):
            return self._emit_fstring(node)

        if isinstance(node, ast.FormattedValue):
            return self._emit_formatted_value(node)

        if isinstance(node, ast.Name):
            return self._emit_var_read(node.id, node)

        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            items: list[str] = []
            for el in node.elts:
                if isinstance(el, ast.Starred):
                    self._use_py("list")
                    items.append(f"...__pe.py.list({self.emit_expr(el.value)})")
                else:
                    items.append(self.emit_expr(el))
            if isinstance(node, ast.Set):
                self._use_py("set")
                return f"__pe.py.set([{', '.join(items)}])"
            return f"[{', '.join(items)}]"

        if isinstance(node, ast.Dict):
            return self._emit_dict(node)

        if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
            return self._emit_list_comp(node)

        if isinstance(node, ast.DictComp):
            return self._emit_dict_comp(node)

        if isinstance(node, ast.NamedExpr):
            return self._emit_named_expr(node)

        if isinstance(node, ast.UnaryOp):
            if isinstance(node.op, ast.Not):
                return f"(!{self.emit_bool(node.operand)})"
            operand = self.emit_expr(node.operand)
            if isinstance(node.op, ast.USub):
                return f"(-({operand}))"
            if isinstance(node.op, ast.UAdd):
                return f"(+({operand}))"
            return f"(~({operand}))"

        if isinstance(node, ast.BoolOp):
            return self._emit_bool_op(node)

        if isinstance(node, ast.BinOp):
            return self._emit_bin_op(node)

        if isinstance(node, ast.Compare):
            return self._emit_compare(node)

        if isinstance(node, ast.IfExp):
            test = self.emit_bool(node.test)
            with self._after(node.test, True):
                body = self.emit_expr(node.body)
            with self._after(node.test, False):
                orelse = self.emit_expr(node.orelse)
            return f"({test} ? ({body}) : ({orelse}))"

        if isinstance(node, ast.Subscript):
            return self._emit_subscript(node)

        if isinstance(node, ast.Attribute):
            return self._emit_attribute(node)

        if isinstance(node, ast.Lambda):
            return self._emit_lambda(node)

        if isinstance(node, ast.Call):
            return self._emit_call(node)

        what = {
            ast.Await: "await",
            ast.Yield: "yield",
            ast.YieldFrom: "yield from",
            ast.Starred: "a *starred value here",
            ast.Slice: "a slice outside [...]",
        }.get(type(node), type(node).__name__)
        raise self._fail(f"{what} isn't supported in browser code", node)

    # --- statements ---

    def emit_statements(self, stmts: list[ast.stmt], return_last: bool = False) -> str:
        if not stmts:
            return ""
        out: list[str] = []
        last_idx = len(stmts) - 1
        for idx, stmt in enumerate(stmts):
            part = self.emit_statement(stmt, as_return=return_last and idx == last_idx)
            if part:
                out.append(self._mark(stmt) + part)
        return " ".join(out)

    def emit_body(self, stmts: list[ast.stmt], return_last: bool = False, args: ast.arguments | None = None) -> str:
        """A function's body: its locals declared at the top, as Python scopes them, then its statements. A
        parameter (of `args`) the body assigns to is already declared."""
        params = set(arg_names(args)) if args is not None else set()
        decl = self._declare([n for n in scope_locals(stmts) if n not in params])
        return decl + self.emit_statements(stmts, return_last=return_last) + self._end

    def emit_statement(self, node: ast.stmt, as_return: bool = False) -> str:
        if isinstance(node, (ast.Pass, ast.Nonlocal)):
            return ""

        if isinstance(node, ast.Global):
            raise self._fail("`global` isn't supported in browser code: the browser has no module variables to assign", node)

        if isinstance(node, ast.Return):
            return f"return {self.emit_expr(node.value)};" if node.value is not None else "return null;"

        if isinstance(node, ast.Raise):
            return self._emit_raise(node)

        if isinstance(node, ast.Assign):
            val_js = self.emit_expr(node.value)
            if len(node.targets) == 1:
                return self._emit_assign_target(node.targets[0], val_js)
            tmp = self._new_tmp("v")
            parts = [self._emit_assign_target(tgt, tmp) for tgt in node.targets]
            return f"{{ const {tmp} = {val_js}; {' '.join(parts)} }}"

        if isinstance(node, ast.AnnAssign):
            if node.value is None:
                return ""
            return self._emit_assign_target(node.target, self.emit_expr(node.value))

        if isinstance(node, ast.AugAssign):
            return self._emit_aug_assign(node)

        if isinstance(node, ast.Delete):
            parts = []
            for tgt in node.targets:
                if isinstance(tgt, ast.Subscript) and not isinstance(tgt.slice, ast.Slice):
                    self._use_py("delitem")
                    parts.append(f"__pe.py.delitem({self.emit_expr(tgt.value)}, {self.emit_expr(tgt.slice)});")
                else:
                    raise self._fail("only `del d[key]` and `del xs[i]` are supported in browser code", tgt)
            return " ".join(parts)

        if isinstance(node, ast.If):
            return self._emit_if_stmt(node, as_return=as_return)

        if isinstance(node, ast.For):
            return self._emit_for_stmt(node)

        if isinstance(node, ast.While):
            if node.orelse:
                raise self._fail("while ... else isn't supported in browser code", node)
            self._use_py("bool")
            test = self.emit_expr(node.test)
            body = self.emit_statements(node.body)
            return f"while (__pe.py.bool({test})) {{ {body} }}"

        if isinstance(node, ast.Break):
            return "break;"

        if isinstance(node, ast.Continue):
            return "continue;"

        if isinstance(node, ast.Try):
            return self._emit_try_stmt(node, as_return=as_return)

        if isinstance(node, ast.Assert):
            self._use_py("bool")
            self._use_py("exc")
            msg = f"[{self.emit_expr(node.msg)}]" if node.msg is not None else "[]"
            return f'if (!__pe.py.bool({self.emit_expr(node.test)})) throw __pe.py.exc("AssertionError", {msg});'

        if isinstance(node, ast.FunctionDef):
            return self._emit_nested_def(node)

        if isinstance(node, ast.Expr):
            if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                return ""  # a docstring
            # Support multi-action tuple expression in lambdas/handlers: `((a := 1), (b := 2))`
            if isinstance(node.value, ast.Tuple) and any(
                isinstance(e, (ast.NamedExpr, ast.Call)) for e in node.value.elts
            ):
                seq = [f"{self.emit_expr(e)};" for e in node.value.elts]
                return " ".join(seq)
            expr = self.emit_expr(node.value)
            return f"return {expr};" if as_return else f"{expr};"

        what = {
            ast.With: "with",
            ast.AsyncWith: "async with",
            ast.ClassDef: "class",
            ast.Import: "import",
            ast.ImportFrom: "import",
            ast.AsyncFor: "async for",
            ast.AsyncFunctionDef: "async def",
        }.get(type(node), type(node).__name__.lower())
        raise self._fail(f"`{what}` isn't supported in browser code", node)

    def _emit_raise(self, node: ast.Raise) -> str:
        exc = node.exc
        if exc is None:
            if not self._exc_stack:
                raise self._fail("a bare `raise` works only inside an except block in browser code", node)
            return f"throw {self._exc_stack[-1]};"
        if isinstance(exc, ast.Name) and exc.id in EXCEPTIONS:
            self._use_py("exc")
            return f'throw __pe.py.exc("{exc.id}", []);'
        if isinstance(exc, ast.Call) and isinstance(exc.func, ast.Name) and exc.func.id in EXCEPTIONS:
            return f"throw {self._emit_call(exc)};"
        if isinstance(exc, ast.Name) and (exc.id in self.locals or exc.id in self._local_aliases):
            return f"throw {self._local_js(exc.id)};"  # raise err, as caught
        raise self._fail(
            "browser code can raise Python's builtin exceptions (ValueError(...), KeyError(...), ...) or re-raise one "
            "it caught", exc
        )

    def _emit_nested_def(self, node: ast.FunctionDef) -> str:
        if node.decorator_list:
            raise self._fail("decorators on a def inside a function aren't supported in browser code", node)
        name = node.name
        if name not in self.locals:
            self.locals.add(name)
        self._local_def_args[name] = node.args
        prev_async = self.needs_async
        self.needs_async = False
        with self._scoped():
            params, prelude = self._signature(node.args, node)
            self._exc_stack, saved_exc = [], self._exc_stack
            body = prelude + self.emit_body(node.body, args=node.args)
            self._exc_stack = saved_exc
        was_async = self.needs_async
        self.needs_async = prev_async
        if was_async:
            raise self._fail(f"{name}() calls the server: a def inside a function can't wait for it in the browser", node)
        return f"{js_local(name)} = ({', '.join(params)}) => {{ {body} }};"

    # --- handlers ---

    def emit_handler_fn(self, node: ast.AST | None, default_param: str = "e") -> dict[str, Any]:
        """Compiles an event handler attribute expression into `{ code: '(s, p, e) => ...', async: bool }`."""
        if self._place is None:
            return self._emit_handler_fn(node, default_param)
        # It runs later, and may change state first: what state said where its element was rendered no longer holds
        guard, self._place.guard = self._place.guard, f_decided(self._place.guard)
        try:
            return self._emit_handler_fn(node, default_param)
        finally:
            self._place.guard = guard

    def _emit_handler_fn(self, node: ast.AST | None, default_param: str) -> dict[str, Any]:
        prev_async = self.needs_async
        self.needs_async = False

        if self._place is not None and self._place.env is not self._place.handler_env:
            # It runs later, with the locals as the component left them
            saved_env, self._place.env = self._place.env, self._place.handler_env
            try:
                return self.emit_handler_fn(node, default_param)
            finally:
                self._place.env = saved_env
                self.needs_async = prev_async

        if isinstance(node, ast.Name):
            bname = node.id
            chosen = self._flow_value(bname)
            if isinstance(chosen, (Leaf, Cond, Opaque)):
                self.needs_async = prev_async
                return {"code": self._emit_chosen_handler(chosen, default_param, node), "async": False}
            if bname in self._call_runners:
                self.used_modules.add("call")
                self.needs_async = prev_async
                return {"code": f"(s, p, {default_param}) => s.__call({self._call_runners[bname]})", "async": False}
            if bname in self._server_fns and bname not in self.locals:
                # onClick={save}: calls the server function, which gets no arguments from an event
                args = self._fn_args.get(bname)
                if args is not None and len(args.args) - len(args.defaults) > 0:
                    raise self._fail(
                        f"{bname}() takes arguments: pass them in a lambda, onClick={{lambda: {bname}(...)}}", node
                    )
                self.used_modules.add("server")
                self.needs_async = prev_async or True
                return {"code": f"async (s, p, {default_param}) => {{ await __lyn.callServer({json.dumps(bname)}, []); }}", "async": True}
            if bname in self._local_handlers:
                self.needs_async = prev_async
                if bname in self._inlining:
                    raise self._fail(f"{bname}() calls itself: recursion isn't supported in a component's handlers", node)
                self._inlining.append(bname)
                try:
                    return self.emit_handler_fn(self._local_handlers[bname], default_param=default_param)
                finally:
                    self._inlining.pop()

        in_handler, self._in_handler = self._in_handler, True
        with self._scoped():
            self._async_ok = True
            if isinstance(node, (ast.FunctionDef, ast.Lambda)):
                if isinstance(node, ast.FunctionDef):
                    js_params, prelude = self._signature(node.args, node)
                else:
                    js_params, prelude = self._params(node.args, node), ""
                names = [a.arg for a in node.args.args]
                if not js_params:
                    js_params.append(default_param)
                elif names:
                    self._dom_vars.add(names[0])
                if isinstance(node, ast.FunctionDef):
                    self._exc_stack, saved_exc = [], self._exc_stack
                    body_js = prelude + self.emit_body(node.body, return_last=(default_param == "el"), args=node.args)
                    self._exc_stack = saved_exc
                else:
                    body_js = self._emit_lambda_handler_body(node.body, as_return=(default_param == "el"))
            else:
                js_params = [default_param]
                body_js = self._emit_lambda_handler_body(node, as_return=(default_param == "el"))
        self._in_handler = in_handler
        prefix = "async " if self.needs_async else ""
        code = f"{prefix}(s, p, {', '.join(js_params)}) => {{ {body_js} }}"

        was_async = self.needs_async
        self.needs_async = prev_async or was_async
        return {"code": code, "async": was_async}

    def _emit_lambda_handler_body(self, body: ast.AST | None, as_return: bool = False) -> str:
        if body is None:
            return ""
        # A walrus in a handler expression assigns a local of the handler (or a state variable)
        decl = self._declare([n.target.id for n in _walk_scope(body) if isinstance(n, ast.NamedExpr)])
        # Handle `lambda: ((a := 1), (b := 2))` sequential statements cleanly
        if isinstance(body, ast.Tuple) and any(isinstance(e, (ast.NamedExpr, ast.Call)) for e in body.elts):
            parts = [f"{self._mark(e)}{self.emit_expr(e)};" for e in body.elts]
            return decl + " ".join(parts) + self._end
        expr = self.emit_expr(body)
        return decl + self._mark(body) + (f"return {expr};" if as_return else f"{expr};") + self._end

    # --- JSX ---

    def emit_head(self, tree: Any) -> str:
        """What a Page.head() call gives the browser: text, so markup in it is compiled to the text of its tags."""
        self._head = True
        self._use_py("str")
        return f"((__h) => {self.emit_root(tree)})((v) => {_HEAD_TEXT_JS})"

    def _emit_head_markup(self, jnode: Any) -> str:
        """Markup as a JS string; `__h` escapes a value."""
        if isinstance(jnode, TextNode):
            return json.dumps(_html.escape(jnode.text))
        if isinstance(jnode, FragmentNode):
            texts = ['""', *(self._emit_head_markup(c) for c in jnode.children)]
            return f"({' + '.join(texts)})"
        if isinstance(jnode, ExprNode):
            expr = self._parse(jnode.code, jnode.line)
            js = self.emit_expr(expr)
            if any(jsx_id(n) is not None for n in ast.walk(expr)):  # (text already)
                return f"[{js}].flat(9).filter((v) => typeof v === 'string').join('')"
            return f"__h({js})"
        if not isinstance(jnode, ElementNode):
            raise CompileError(
                f"<{jnode.name}> can't be in a Page.head() that changes in the browser: write the tags themselves",
                file=self._file,
                line=jnode.line,
                col=jnode.col,
            )
        parts = [json.dumps(f"<{jnode.tag}")]
        for a in jnode.attrs:
            if a.kind == "bool":
                parts.append(json.dumps(f" {a.name}"))
            elif a.kind == "string":
                parts.append(json.dumps(f' {a.name}="{_html.escape(str(a.value))}"'))
            elif not EVENT_ATTR_RE.match(a.name):
                value = self.emit_expr(self._parse(a.value, a.line))
                name = json.dumps(f" {a.name}")
                parts.append(f"((v) => v == null || v === false ? '' : {name} + (v === true ? '' : '=\"' + __h(v) + '\"'))({value})")
        parts.append('">"')
        if jnode.tag.lower() not in VOID_TAGS:
            parts.extend(self._emit_head_markup(c) for c in jnode.children)
            parts.append(json.dumps(f"</{jnode.tag}>"))
        return f"({' + '.join(parts)})"

    def emit_jsx_vnode(self, jnode: Any) -> str:
        if self._head:
            return self._emit_head_markup(jnode)
        self.used_modules.add("blocks")

        if isinstance(jnode, TextNode):
            return json.dumps(jnode.text)

        if isinstance(jnode, ExprNode):
            return self.emit_expr(self._parse(jnode.code, jnode.line))

        if isinstance(jnode, FragmentNode):
            kids = [self.emit_jsx_vnode(c) for c in jnode.children]
            return f"__pe.frag({', '.join(kids)})"

        if isinstance(jnode, ElementNode):
            attrs_pairs: list[str] = []
            perm_js: str | None = None
            for a in jnode.attrs:
                if a.name == "permission":
                    if a.kind == "string":
                        perm_js = json.dumps(a.value)
                    elif a.kind == "expr":
                        perm_js = self.emit_expr(self._parse(a.value, a.line))
                    continue
                key_js = json.dumps(a.name)
                if EVENT_ATTR_RE.match(a.name):
                    if a.kind == "expr":
                        val_js = self._emit_inline_vnode_handler(
                            self._parse(a.value, a.line), "el" if a.name == "onMount" else "e"
                        )
                    else:
                        val_js = "null"
                elif a.kind == "string":
                    val_js = json.dumps(a.value)
                elif a.kind == "bool":
                    val_js = "true"
                else:
                    val_js = self.emit_expr(self._parse(a.value, a.line))
                attrs_pairs.append(f"{key_js}: {val_js}")
            attrs_js = "null" if not attrs_pairs else f"{{ {', '.join(attrs_pairs)} }}"
            kids = [self.emit_jsx_vnode(c) for c in jnode.children]
            args = [json.dumps(jnode.tag), attrs_js, *kids]
            h_js = f"__pe.h({', '.join(args)})"
            if perm_js is not None:
                self._use_py("is_allowed")
                return f"(__pe.py.is_allowed({perm_js}) ? {h_js} : null)"
            return h_js

        if isinstance(jnode, ComponentNode):
            reason = self._renders(jnode.name) if self._strict and self._renders is not None else None
            if reason is not None:
                raise CompileError(
                    f"<{jnode.name}> {reason}, so the browser can't render it, and this markup is rendered by the "
                    "browser when state changes (an if that reads state chooses it). Keep it in markup that stays, and "
                    "put the if around what changes: {<p>...</p> if ... else None}",
                    file=self._file,
                    line=jnode.line,
                    col=jnode.col,
                )
            self.used_modules.add("components")
            self.used_components.setdefault(jnode.name, (jnode.line or 1, jnode.col or 1))
            props_pairs: list[str] = []
            key_js = "null"
            perm_js = None
            for a in jnode.attrs:
                if a.name == "key":
                    if a.kind == "string":
                        key_js = json.dumps(a.value)
                    elif a.kind == "expr":
                        key_js = self.emit_expr(self._parse(a.value, a.line))
                    continue
                if a.name == "permission":
                    if a.kind == "string":
                        perm_js = json.dumps(a.value)
                    elif a.kind == "expr":
                        perm_js = self.emit_expr(self._parse(a.value, a.line))
                    continue
                k = json.dumps(a.name)
                if a.kind == "string":
                    v = json.dumps(a.value)
                elif a.kind == "bool":
                    v = "true"
                else:
                    tree = self._parse(a.value, a.line)
                    if EVENT_ATTR_RE.match(a.name):
                        v = self._emit_inline_vnode_handler(tree, "e")
                    else:
                        v = self.emit_expr(tree)
                props_pairs.append(f"{k}: {v}")
            children_js = "undefined"
            if jnode.children:
                kids = [self.emit_jsx_vnode(c) for c in jnode.children]
                children_js = f"__pe.frag({', '.join(kids)})"
            # (the page has its code: see compiler/browser_components.py)
            comp_ref = f"__pe.comps[{json.dumps(self._component_keys.get(jnode.name, jnode.name))}]"
            call_js = f"__pe.c({comp_ref}, {{ {', '.join(props_pairs)} }}, {children_js}, {key_js})"
            if perm_js is not None:
                self._use_py("is_allowed")
                return f"(__pe.py.is_allowed({perm_js}) ? {call_js} : null)"
            return call_js

        return "null"

    def _emit_inline_vnode_handler(self, node: ast.AST, default_param: str) -> str:
        prev_async = self.needs_async
        res = self.emit_handler_fn(node, default_param=default_param)
        self.needs_async = prev_async  # (it waits for the server itself; the markup it is in doesn't)
        return res["code"]

    # --- names ---

    def _emit_var_ref(self, name: str, node: ast.AST | None = None) -> str:
        """A name as something assigned to (x += 1)."""
        if name in self._local_aliases or name in self.locals:
            return self._local_js(name)
        if name in self._state_vars:
            self._use("state", name)
            return f"s.{name}"
        if name in self._prop_vars:
            self._use("prop", name)
            self.used_props.add(name)
            return f"p.{name}"
        raise self._fail(f"{name} isn't a local of this function or a state variable", node)

    def _emit_var_read(self, name: str, node: ast.AST | None = None) -> str:
        if name in self._local_aliases or name in self.locals:
            return self._local_js(name)
        value = self._flow_value(name)
        if value is not None:
            return self._emit_value(name, value, node)
        if name in self._state_vars:
            self._use("state", name)
            return f"s.{name}"
        if name in self._derived_vars:
            return f"({self.emit_expr(self._derived_vars[name])})"
        if name in self._prop_vars:
            self.used_props.add(name)
            return f"p.{name}"
        if name in self._call_runners:
            self.used_modules.add("call")
            return f"(...__a) => s.__call({self._call_runners[name]}, ...__a)"
        if name in self._local_handlers:
            return self._emit_local_handler_value(name, node)
        if name in self._module_consts:
            if self._require is not None:
                self._require(name, node)
            self.used_fns.add(name)
            return f"__pe.fn.{name}"
        if name in BROWSER_GLOBALS:
            return name
        # A builtin or a file function passed as a value (sorted(xs, key=len), map(str, xs))
        if name in BUILTIN_MAP:
            self._use_py(BUILTIN_MAP[name])
            return f"__pe.py.{BUILTIN_MAP[name]}"
        if name in self._browser_fns:
            if self._require is not None:
                self._require(name, node)
            self.used_fns.add(name)
            return f"__pe.fn.{name}"
        if name in self._server_fns:
            raise self._fail(
                f"{name} runs on the server (a handler calls it, so it is an RPC): browser code can call it, not pass "
                "it around as a value", node
            )
        raise self._fail(self._unknown_name(name), node)

    def _unknown_name(self, name: str) -> str:
        if name in self._unavailable:
            return self._unavailable[name]
        if name in self._component_names:
            return f"{name} is a component: render it as <{name} /> instead of using it as a value in browser code"
        if name in EXCEPTIONS:
            return f"{name} can be raised, caught or passed to isinstance() in browser code, not used as a value"
        return (
            f"{name} isn't defined here, so the browser can't use it: browser code can read its function's locals, "
            "the component's state, props and locals the browser can compute, this file's functions and constants, "
            "and the builtins docs/browser-stdlib.md lists"
        )

    def _emit_local_handler_value(self, name: str, node: ast.AST | None) -> str:
        """A component's own def or lambda passed as a value (sorted(rows, key=by_name))."""
        lh = self._local_handlers[name]
        if name in self._inlining:
            raise self._fail(f"{name}() calls itself: recursion isn't supported in a component's handlers", node)
        self._inlining.append(name)
        prev_async = self.needs_async
        self.needs_async = False
        try:
            with self._scoped():
                params, prelude = self._signature(lh.args, lh)  # type: ignore[attr-defined]
                if isinstance(lh, ast.FunctionDef):
                    self._exc_stack, saved_exc = [], self._exc_stack
                    body = prelude + self.emit_body(lh.body, args=lh.args)
                    self._exc_stack = saved_exc
                else:
                    body = f"return {self.emit_expr(lh.body)};"  # type: ignore[attr-defined]
        finally:
            self._inlining.pop()
        was_async = self.needs_async
        self.needs_async = prev_async or was_async
        return f"({'async ' if was_async else ''}({', '.join(params)}) => {{ {body} }})"

    def _emit_named_expr(self, node: ast.NamedExpr) -> str:
        name = node.target.id
        val = self.emit_expr(node.value)
        if name in self._local_aliases or name in self.locals:
            return f"({self._local_js(name)} = {val})"
        if name in self._state_vars:
            self._use("state", name)
            return f"(s.{name} = {val})"
        if self._place is not None and not self._in_handler:
            raise self._fail(
                f"{name} := ... is inside an expression that the browser computes again when state changes, which it "
                f"can't follow. Assign it in a statement of its own: {name} = ...",
                node,
            )
        raise self._fail(f"{name} := ... needs a local or a state variable called {name} here", node)

    # --- assignment ---

    def _emit_assign_target(self, tgt: ast.AST, val_js: str) -> str:
        if isinstance(tgt, ast.Name):
            name = tgt.id
            if name in self._local_aliases or name in self.locals:
                return f"{self._local_js(name)} = {val_js};"
            if name in self._state_vars:
                self._use("state", name)
                return f"s.{name} = {val_js};"
            self.locals.add(name)
            return f"let {js_local(name)} = {val_js};"
        if isinstance(tgt, ast.Attribute):
            return f"{self.emit_expr(tgt.value)}.{tgt.attr} = {val_js};"
        if isinstance(tgt, ast.Subscript):
            if isinstance(tgt.slice, ast.Slice):
                raise self._fail("assigning to a slice isn't supported in browser code", tgt)
            self._use_py("setitem")
            return f"__pe.py.setitem({self.emit_expr(tgt.value)}, {self.emit_expr(tgt.slice)}, {val_js});"
        if isinstance(tgt, (ast.Tuple, ast.List)):
            return self._emit_unpack(tgt, val_js)
        raise self._fail(f"can't assign to {type(tgt).__name__} in browser code", tgt)

    def _emit_unpack(self, tgt: ast.Tuple | ast.List, val_js: str) -> str:
        """a, b = v; a[i], a[j] = a[j], a[i]; first, *rest = v: the value is unpacked (ValueError when the counts
        don't match, as in Python), then each target is assigned in turn."""
        stars = [i for i, el in enumerate(tgt.elts) if isinstance(el, ast.Starred)]
        if len(stars) > 1:
            raise self._fail("multiple starred expressions in assignment", tgt)
        star = stars[0] if stars else -1
        n = len(tgt.elts)
        self._use_py("unpack")
        tmp = self._new_tmp("d")
        parts: list[str] = []
        for i, el in enumerate(tgt.elts):
            target = el.value if isinstance(el, ast.Starred) else el
            parts.append(self._emit_assign_target(target, f"{tmp}[{i}]"))
        return f"{{ const {tmp} = __pe.py.unpack({val_js}, {n}, {star}); {' '.join(parts)} }}"

    def _emit_aug_item(self, tgt: ast.Subscript, op: ast.operator, value: ast.expr) -> str:
        """d[k] += v: reads the item and sets it. Python evaluates d, k and v once each, so when d or k is more
        than a name, an attribute or a literal they go in as arguments."""
        self._use_py("setitem")

        def plain(n: ast.expr) -> bool:
            return isinstance(n, (ast.Name, ast.Constant)) or (isinstance(n, ast.Attribute) and plain(n.value))

        if plain(tgt.value) and plain(tgt.slice):
            item = ast.Subscript(value=tgt.value, slice=tgt.slice, ctx=ast.Load())
            ast.copy_location(item, tgt)
            obj_js, key_js = self.emit_expr(tgt.value), self.emit_expr(tgt.slice)
            new_js = self._emit_bin_op(ast.copy_location(ast.BinOp(left=item, op=op, right=value), tgt))
            return f"__pe.py.setitem({obj_js}, {key_js}, {new_js});"
        args = ", ".join(self.emit_expr(n) for n in (tgt.value, tgt.slice, value))
        o, k, v = self._new_tmp("o"), self._new_tmp("k"), self._new_tmp("v")
        saved_aliases = dict(self._local_aliases)
        saved_locals = set(self.locals)
        for py_name, js in ((o, o), (k, k), (v, v)):
            self.locals.add(py_name)
            self._local_aliases[py_name] = js
        item = ast.Subscript(value=ast.Name(o, ast.Load()), slice=ast.Name(k, ast.Load()), ctx=ast.Load())
        new_js = self._emit_bin_op(ast.copy_location(ast.BinOp(left=item, op=op, right=ast.Name(v, ast.Load())), tgt))
        self._local_aliases = saved_aliases
        self.locals = saved_locals
        return f"(({o}, {k}, {v}) => __pe.py.setitem({o}, {k}, {new_js}))({args});"

    _AUG_HELPERS: dict[type, str] = {
        ast.Add: "add",
        ast.Mult: "mul",
        ast.Div: "div",
        ast.FloorDiv: "floordiv",
        ast.Mod: "mod",
        ast.BitOr: "bitor",
    }
    _AUG_JS: dict[type, str] = {
        ast.Sub: "-",
        ast.Pow: "**",
        ast.BitAnd: "&",
        ast.BitXor: "^",
        ast.LShift: "<<",
        ast.RShift: ">>",
    }

    def _emit_aug_assign(self, node: ast.AugAssign) -> str:
        if isinstance(node.target, ast.Subscript) and not isinstance(node.target.slice, ast.Slice):
            return self._emit_aug_item(node.target, node.op, node.value)
        val_js = self.emit_expr(node.value)
        if isinstance(node.target, ast.Name):
            ref = self._emit_var_ref(node.target.id, node.target)
        elif isinstance(node.target, ast.Attribute):
            ref = self.emit_expr(node.target)
        else:
            raise self._fail("this augmented assignment isn't supported in browser code", node)
        op = type(node.op)
        if op in self._AUG_HELPERS:
            helper = self._AUG_HELPERS[op]
            self._use_py(helper)
            return f"{ref} = __pe.py.{helper}({ref}, {val_js});"
        if op in self._AUG_JS:
            return f"{ref} = ({ref}) {self._AUG_JS[op]} ({val_js});"
        raise self._fail(f"the {op.__name__} operator isn't supported in browser code", node)

    # --- strings ---

    def _emit_fstring(self, node: ast.JoinedStr) -> str:
        if not node.values:
            return '""'
        parts: list[str] = []
        for part in node.values:
            if isinstance(part, ast.Constant) and isinstance(part.value, str):
                if part.value:
                    parts.append(json.dumps(part.value))
            elif isinstance(part, ast.FormattedValue):
                parts.append(self._emit_formatted_value(part))
        if not parts:
            return '""'
        return f"({' + '.join(parts)})"

    def _emit_formatted_value(self, node: ast.FormattedValue) -> str:
        val_js = self.emit_expr(node.value)
        conv = {114: "repr", 115: "str", 97: "ascii"}.get(node.conversion)
        if conv is not None:
            self._use_py(conv)
            val_js = f"__pe.py.{conv}({val_js})"
        if node.format_spec is not None:
            self._use_py("fmt")
            spec_js = self.emit_expr(node.format_spec)
            return f"__pe.py.fmt({val_js}, {spec_js})"
        if conv is not None:
            return val_js
        self._use_py("fstr")
        return f"__pe.py.fstr({val_js})"

    # --- operators ---

    def _async_iife(self, params: str, body: str, args: str, was_async: bool) -> str:
        if was_async:
            return f"(await (async ({params}) => {body})({args}))"
        return f"(({params}) => {body})({args})"

    def _emit_bool_op(self, node: ast.BoolOp) -> str:
        if self._place is None:
            return self._emit_operands(node)
        with self._when(True):
            return self._emit_operands(node)

    def _emit_operands(self, node: ast.BoolOp) -> str:
        self._use_py("bool")
        acc = self.emit_expr(node.values[0])
        for before, value in zip(node.values, node.values[1:]):
            if self._place is not None:  # (_emit_bool_op puts it back)
                self._place.guard = f_and(self._place.guard, self._outcome(before, isinstance(node.op, ast.And)))
            prev_async = self.needs_async
            self.needs_async = False
            nxt = self.emit_expr(value)
            was_async = self.needs_async
            self.needs_async = prev_async or was_async
            if isinstance(node.op, ast.And):
                body = f"__pe.py.bool(__t) ? ({nxt}) : __t"
            else:
                body = f"__pe.py.bool(__t) ? __t : ({nxt})"
            acc = self._async_iife("__t", body, acc, was_async)
        return acc

    _BIN_HELPERS: dict[type, str] = {
        ast.Add: "add",
        ast.Mult: "mul",
        ast.Div: "div",
        ast.FloorDiv: "floordiv",
        ast.Mod: "mod",
        ast.BitOr: "bitor",  # dict | dict merges, in order
    }
    _BIN_JS: dict[type, str] = {
        ast.Sub: "-",
        ast.Pow: "**",
        ast.BitAnd: "&",
        ast.BitXor: "^",
        ast.LShift: "<<",
        ast.RShift: ">>",
    }

    def _emit_bin_op(self, node: ast.BinOp) -> str:
        l = self.emit_expr(node.left)
        r = self.emit_expr(node.right)
        op = type(node.op)
        if op in self._BIN_HELPERS:
            helper = self._BIN_HELPERS[op]
            self._use_py(helper)
            return f"__pe.py.{helper}({l}, {r})"
        if op in self._BIN_JS:
            return f"(({l}) {self._BIN_JS[op]} ({r}))"
        raise self._fail(f"the {op.__name__} operator isn't supported in browser code", node)

    _CMP_HELPERS: dict[type, str] = {ast.Lt: "lt", ast.LtE: "le", ast.Gt: "gt", ast.GtE: "ge"}

    def _emit_compare(self, node: ast.Compare) -> str:
        parts: list[str] = []
        left_js = self.emit_expr(node.left)
        left_node: ast.expr = node.left
        for op, comp in zip(node.ops, node.comparators):
            right_js = self.emit_expr(comp)
            if isinstance(op, ast.Eq):
                self._use_py("eq")
                parts.append(f"__pe.py.eq({left_js}, {right_js})")
            elif isinstance(op, ast.NotEq):
                self._use_py("eq")
                parts.append(f"(!__pe.py.eq({left_js}, {right_js}))")
            elif type(op) in self._CMP_HELPERS:
                helper = self._CMP_HELPERS[type(op)]
                self._use_py(helper)
                parts.append(f"__pe.py.{helper}({left_js}, {right_js})")
            elif isinstance(op, (ast.Is, ast.IsNot)):
                none_side = any(isinstance(n, ast.Constant) and n.value is None for n in (left_node, comp))
                if none_side:  # None is null or undefined in the browser
                    parts.append(f"(({left_js}) {'==' if isinstance(op, ast.Is) else '!='} ({right_js}))")
                else:
                    parts.append(f"(({left_js}) {'===' if isinstance(op, ast.Is) else '!=='} ({right_js}))")
            elif isinstance(op, ast.In):
                self._use_py("contains")
                parts.append(f"__pe.py.contains({right_js}, {left_js})")
            elif isinstance(op, ast.NotIn):
                self._use_py("contains")
                parts.append(f"(!__pe.py.contains({right_js}, {left_js}))")
            left_js = right_js
            left_node = comp
        return f"({' && '.join(parts)})" if len(parts) > 1 else parts[0]

    def _emit_subscript(self, node: ast.Subscript) -> str:
        recv = self.emit_expr(node.value)
        if isinstance(node.slice, ast.Slice):
            self._use_py("slice")
            lo = self.emit_expr(node.slice.lower) if node.slice.lower is not None else "null"
            hi = self.emit_expr(node.slice.upper) if node.slice.upper is not None else "null"
            st = self.emit_expr(node.slice.step) if node.slice.step is not None else "null"
            return f"__pe.py.slice({recv}, {lo}, {hi}, {st})"
        self._use_py("getitem")
        idx = self.emit_expr(node.slice)
        return f"__pe.py.getitem({recv}, {idx})"

    def _emit_attribute(self, node: ast.Attribute) -> str:
        if isinstance(node.value, ast.Name) and node.value.id == "Page" and node.attr == "path":
            self.used_modules.add("nav")
            return "location.pathname"
        # type(x).__name__ and x.__class__.__name__: Python's name for the value's type
        if node.attr == "__name__":
            inner = node.value
            if isinstance(inner, ast.Call) and isinstance(inner.func, ast.Name) and inner.func.id == "type" and len(inner.args) == 1:
                self._use_py("type_name")
                return f"__pe.py.type_name({self.emit_expr(inner.args[0])})"
            if isinstance(inner, ast.Attribute) and inner.attr == "__class__":
                self._use_py("type_name")
                return f"__pe.py.type_name({self.emit_expr(inner.value)})"
        if node.attr.startswith("__") and node.attr.endswith("__"):
            raise self._fail(f".{node.attr} isn't supported in browser code", node)
        recv = self.emit_expr(node.value)
        return f"{recv}.{node.attr}"

    def _emit_lambda(self, node: ast.Lambda) -> str:
        if any(isinstance(n, ast.NamedExpr) for n in _walk_scope(node.body)):
            raise self._fail("an assignment expression (:=) inside a lambda isn't supported in browser code", node)
        prev_async = self.needs_async
        self.needs_async = False
        with self._scoped():
            params = self._params(node.args, node)
            body = self.emit_expr(node.body)
        was_async = self.needs_async
        self.needs_async = prev_async
        return f"{'async ' if was_async else ''}({', '.join(params)}) => ({body})"

    # --- comprehensions ---

    def _emit_list_comp(self, node: ast.ListComp | ast.SetComp | ast.GeneratorExp) -> str:
        self._use_py("list")
        prev_async = self.needs_async
        self.needs_async = False
        with self._scoped():
            outer_iters = self._eval_comp_iters_and_bind(node.generators)
            inner = f"__r.push({self.emit_expr(node.elt)});"
            code = self._wrap_comprehensions(node.generators, inner, outer_iters)
        was_async = self.needs_async
        self.needs_async = prev_async or was_async
        js = self._async_iife("", f"{{ const __r = []; {code} return __r; }}", "", was_async)
        if isinstance(node, ast.SetComp):
            self._use_py("set")
            return f"__pe.py.set({js})"
        return js

    def _emit_dict(self, node: ast.Dict) -> str:
        """A dict display. A JS object literal lists integer-like keys first ({"b": 1, 10: 2} would loop as 10, b),
        so one whose keys aren't all known and already in JS's order is built in order by __pe.py.dict_lit()."""
        keys = _literal_dict_keys(node)
        if keys is not None:
            pairs = [f"{json.dumps(k)}: {self.emit_expr(v)}" for k, v in zip(keys, node.values)]
            return f"({{ {', '.join(pairs)} }})"
        self._use_py("dict_lit")
        parts: list[str] = []
        for k, v in zip(node.keys, node.values):
            if k is None:
                self._use_py("items")
                parts.append(f"...__pe.py.items({self.emit_expr(v)})")
            else:
                parts.append(f"[{self.emit_expr(k)}, {self.emit_expr(v)}]")
        return f"__pe.py.dict_lit([{', '.join(parts)}])"

    def _emit_dict_comp(self, node: ast.DictComp) -> str:
        self._use_py("list")
        self._use_py("setitem")
        prev_async = self.needs_async
        self.needs_async = False
        with self._scoped():
            outer_iters = self._eval_comp_iters_and_bind(node.generators)
            k_js = self.emit_expr(node.key)
            v_js = self.emit_expr(node.value)
            inner = f"__pe.py.setitem(__r, {k_js}, {v_js});"
            code = self._wrap_comprehensions(node.generators, inner, outer_iters)
        was_async = self.needs_async
        self.needs_async = prev_async or was_async
        return self._async_iife("", f"{{ const __r = {{}}; {code} return __r; }}", "", was_async)

    def _eval_comp_iters_and_bind(self, generators: list[ast.comprehension]) -> list[tuple[str, str, list[str]]]:
        """Evaluate each generator's iterable before binding its target, matching Python scope rules."""
        compiled: list[tuple[str, str, list[str]]] = []
        for gen in generators:
            if gen.is_async:
                raise self._fail("async comprehensions aren't supported in browser code", gen.iter)
            it_js = self.emit_expr(gen.iter)
            tgt_js = self._emit_loop_target(gen.target)
            ifs_js: list[str] = []
            for cond in gen.ifs:
                self._use_py("bool")
                ifs_js.append(self.emit_expr(cond))
            compiled.append((tgt_js, it_js, ifs_js))
        return compiled

    def _wrap_comprehensions(
        self,
        generators: list[ast.comprehension],
        inner_body: str,
        compiled: list[tuple[str, str, list[str]]] | None = None,
    ) -> str:
        if compiled is None:
            compiled = self._eval_comp_iters_and_bind(generators)
        body = inner_body
        for tgt, it, ifs_js in reversed(compiled):
            for cond_js in reversed(ifs_js):
                body = f"if (__pe.py.bool({cond_js})) {{ {body} }}"
            body = f"for (const {tgt} of __pe.py.list({it})) {{ {body} }}"
        return body

    def _emit_loop_target(self, target: ast.AST) -> str:
        """A comprehension's target: names of its own (`const` in its loop)."""
        if isinstance(target, ast.Name):
            self.locals.add(target.id)
            self._local_aliases.pop(target.id, None)
            return js_local(target.id)
        if isinstance(target, (ast.Tuple, ast.List)):
            parts = [self._emit_loop_target(el) for el in target.elts]
            return f"[{', '.join(parts)}]"
        raise self._fail("a comprehension can only assign names (for x in ..., for k, v in ...)", target)

    # --- control flow ---

    def _emit_if_stmt(self, node: ast.If, as_return: bool = False) -> str:
        self._use_py("bool")
        test = self.emit_expr(node.test)
        body = self.emit_statements(node.body, return_last=as_return)
        tail = ""
        if node.orelse:
            if len(node.orelse) == 1 and isinstance(node.orelse[0], ast.If):
                tail = f" else {self._mark(node.orelse[0])}{self._emit_if_stmt(node.orelse[0], as_return=as_return)}"
            else:
                tail = f" else {{ {self.emit_statements(node.orelse, return_last=as_return)} }}"
        return f"if (__pe.py.bool({test})) {{ {body} }}{tail}"

    def _emit_for_stmt(self, node: ast.For) -> str:
        """for x in xs: the loop assigns the function's own x (it keeps the last item after the loop, as in Python)."""
        if node.orelse:
            raise self._fail("for ... else isn't supported in browser code", node)
        self._use_py("list")
        it = self.emit_expr(node.iter)
        item = self._new_tmp("i")
        assign = self._emit_assign_target(node.target, item)
        body = self.emit_statements(node.body)
        return f"for (const {item} of __pe.py.list({it})) {{ {assign} {body} }}"

    def _emit_try_stmt(self, node: ast.Try, as_return: bool = False) -> str:
        """try/except/else/finally. The except clauses are checked in order, by class (a subclass matches too, as in
        Python); an error none of them catches goes on up. `else` runs when the try block finished without one."""
        ok = self._new_tmp("ok") if node.orelse else None
        try_body = self.emit_statements(node.body, return_last=as_return)
        if ok is not None:
            try_body = f"{try_body} {ok} = true;"
        out = f"try {{ {try_body} }}"
        if node.handlers:
            err = self._new_tmp("e")
            branches: list[str] = []
            catch_all = False
            for h in node.handlers:
                names = self._exception_names(h.type)
                self._exc_stack.append(err)
                bind = ""
                if h.name:
                    bind = self._emit_assign_target(ast.copy_location(ast.Name(h.name, ast.Store()), h), err) + " "
                h_body = bind + self.emit_statements(h.body, return_last=as_return)
                self._exc_stack.pop()
                if names is None or "BaseException" in names or "Exception" in names:  # (every error is one)
                    branches.append(f"{{ {h_body} }}")
                    catch_all = True
                    break
                self._use_py("exc_match")
                branches.append(f"if (__pe.py.exc_match({err}, {json.dumps(names)})) {{ {h_body} }}")
            chain = " else ".join(branches)
            if not catch_all:
                chain += f" else {{ throw {err}; }}"
            out += f" catch ({err}) {{ {chain} }}"
        if ok is not None:
            out = f"let {ok} = false; {out} if ({ok}) {{ {self.emit_statements(node.orelse, return_last=as_return)} }}"
        if node.finalbody:
            fin = self.emit_statements(node.finalbody)
            out = f"try {{ {out} }} finally {{ {fin} }}" if ok else f"{out} finally {{ {fin} }}"
        return out

    def _exception_names(self, node: ast.expr | None) -> list[str] | None:
        """The classes an except clause catches; None for a bare `except:`."""
        if node is None:
            return None
        elts = node.elts if isinstance(node, ast.Tuple) else [node]
        names: list[str] = []
        for el in elts:
            if not (isinstance(el, ast.Name) and el.id in CATCHABLE):
                raise self._fail(
                    "browser code can catch Python's builtin exceptions (ValueError, KeyError, TypeError, Exception, "
                    f"...) and RpcError: {ast.unparse(el)} isn't one", el
                )
            names.append(el.id)
        return names

    # --- calls ---

    def _positional(self, node: ast.Call, params: tuple[str, ...], what: str, skip: int = 0) -> list[str]:
        """The call's arguments as positions of params (names after `skip`), keywords put in their place and gaps
        left `undefined`. More arguments than params, or an unknown keyword, is a compile error."""
        args: list[str] = []
        for a in node.args:
            if isinstance(a, ast.Starred):
                raise self._fail(f"*args in a call to {what} isn't supported in browser code", a)
            args.append(self.emit_expr(a))
        if len(args) > len(params):
            raise self._fail(f"{what} takes at most {len(params)} argument(s) in browser code", node)
        by_kw: dict[int, str] = {}
        for kw in node.keywords:
            if kw.arg is None or kw.arg not in params:
                raise self._fail(f"{what} has no parameter {kw.arg or '**'} in browser code", kw.value)
            idx = params.index(kw.arg)
            if idx < len(args) or idx in by_kw:
                raise self._fail(f"{what} got {kw.arg} twice", kw.value)
            by_kw[idx] = self.emit_expr(kw.value)
        if by_kw:
            last = max(by_kw)
            args.extend("undefined" for _ in range(len(args), last + 1))
            for idx, js in by_kw.items():
                args[idx] = js
        return args

    def _plain_args(self, node: ast.Call, what: str) -> list[str]:
        if node.keywords:
            raise self._fail(f"keyword arguments to {what} aren't supported in browser code", node.keywords[0].value)
        out: list[str] = []
        for a in node.args:
            if isinstance(a, ast.Starred):
                self._use_py("list")
                out.append(f"...__pe.py.list({self.emit_expr(a.value)})")
            else:
                out.append(self.emit_expr(a))
        return out

    def _def_params(self, args: ast.arguments) -> tuple[str, ...]:
        return tuple(a.arg for a in [*args.posonlyargs, *args.args])

    def _server_call(self, fname: str, node: ast.Call) -> str:
        if not self._async_ok:
            raise self._fail(
                f"{fname}() runs on the server (a handler calls it, so it is an RPC): browser code that re-renders "
                "markup can't wait for it. Call it in a handler and keep the result in state()",
                node,
            )
        self.used_modules.add("server")
        self.needs_async = True
        js_args = [self.emit_expr(a) for a in node.args]
        if node.keywords:
            kw_obj = "{ " + ", ".join(
                f"{json.dumps(kw.arg)}: {self.emit_expr(kw.value)}" for kw in node.keywords if kw.arg
            ) + " }"
            js_args.append(kw_obj)
        return f"await __lyn.callServer({json.dumps(fname)}, [{', '.join(js_args)}])"

    def _inline_local_call(self, fname: str, node: ast.Call) -> str:
        lh = self._local_handlers[fname]
        if fname in self._inlining:
            raise self._fail(f"{fname}() calls itself: recursion isn't supported in a component's handlers", node)
        js_args = self._positional(node, self._def_params(lh.args), f"{fname}()")  # type: ignore[attr-defined]
        self._inlining.append(fname)
        prev_async = self.needs_async
        self.needs_async = False
        try:
            with self._scoped():
                params, prelude = self._signature(lh.args, lh)  # type: ignore[attr-defined]
                if isinstance(lh, ast.FunctionDef):
                    self._exc_stack, saved_exc = [], self._exc_stack
                    body = prelude + self.emit_body(lh.body, return_last=True, args=lh.args)
                    self._exc_stack = saved_exc
                else:
                    body = self._emit_lambda_handler_body(lh.body, as_return=True)  # type: ignore[attr-defined]
        finally:
            self._inlining.pop()
        was_async = self.needs_async
        self.needs_async = prev_async or was_async
        fn_expr = f"{'async ' if was_async else ''}({', '.join(params)}) => {{ {body} }}"
        call_expr = f"({fn_expr})({', '.join(js_args)})"
        return f"(await {call_expr})" if was_async else call_expr

    def _emit_call(self, node: ast.Call) -> str:
        # 0. Embedded JSX placeholder `__lyn_jsx__(id)`
        if isinstance(node.func, ast.Name) and node.func.id == "__lyn_jsx__" and node.args:
            arg0 = node.args[0]
            if isinstance(arg0, ast.Constant) and isinstance(arg0.value, int):
                return self.emit_jsx_vnode(self._jsx_nodes[arg0.value])

        # 1. `Page.*` reactive helpers
        if (
            isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "Page"
        ):
            m = node.func.attr
            if m == "path":
                self.used_modules.add("nav")
                return "location.pathname"
            if m == "title":
                return f"(document.title = {self.emit_expr(node.args[0])})" if node.args else "document.title"
            if m == "head":
                return f"__lyn.head({self.emit_expr(node.args[0])})" if node.args else "null"
            if m == "redirect":
                self.used_modules.add("nav")
                return f"__lyn.navigate({self.emit_expr(node.args[0])}, {{ replace: true }})" if node.args else "null"
            raise self._fail(f"Page.{m}() isn't available in browser code", node)

        # 1b. `Permissions.allowed(key)` in reactive browser code
        if (
            isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "Permissions"
            and node.func.attr == "allowed"
        ):
            self._use_py("is_allowed")
            arg_js = self.emit_expr(node.args[0]) if node.args else '""'
            return f"__pe.py.is_allowed({arg_js})"

        # 2. `navigate(url, shallow=..., replace=..., reload=..., title=...)`
        if isinstance(node.func, ast.Name) and node.func.id == "navigate" and "navigate" not in self.locals:
            self.used_modules.add("nav")
            url_js = self.emit_expr(node.args[0]) if node.args else '""'
            kw_pairs = [f"{json.dumps(kw.arg)}: {self.emit_expr(kw.value)}" for kw in node.keywords if kw.arg]
            opts_js = f"{{ {', '.join(kw_pairs)} }}"
            return f"__lyn.navigate({url_js}, {opts_js})"

        # 3. Direct function calls (`fn(...)`)
        if isinstance(node.func, ast.Name):
            return self._emit_name_call(node.func.id, node)

        # 4. Method calls (`obj.method(...)`)
        if isinstance(node.func, ast.Attribute):
            return self._emit_method_call(node)

        # 5. Indirect call expression (`fn_expr(...)`)
        callee = self.emit_expr(node.func)
        js_args = self._plain_args(node, "this call")
        return f"({callee})({', '.join(js_args)})"

    def _emit_name_call(self, fname: str, node: ast.Call) -> str:
        what = f"{fname}()"
        # A local of the function being compiled (a lambda or def assigned in it) comes first, as in Python
        if fname in self.locals or fname in self._local_aliases:
            def_args = self._local_def_args.get(fname)
            if def_args is not None and not def_args.vararg and node.keywords:
                js_args = self._positional(node, self._def_params(def_args), what)
            else:
                js_args = self._plain_args(node, what)
            return f"{self._local_js(fname)}({', '.join(js_args)})"

        if fname in self._call_runners:
            self.used_modules.add("call")
            self.needs_async = True
            all_args = [str(self._call_runners[fname]), *self._plain_args(node, what)]
            return f"await s.__call({', '.join(all_args)})"

        if fname in self._local_handlers:
            return self._inline_local_call(fname, node)

        if fname in self._server_fns:
            return self._server_call(fname, node)

        if fname in self._browser_fns:
            if self._require is not None:
                self._require(fname, node)
            self.used_fns.add(fname)
            params = self._def_params(self._fn_args[fname]) if fname in self._fn_args else None
            if params is not None and not self._fn_args[fname].vararg:
                js_args = self._positional(node, params, what)
            else:
                js_args = self._plain_args(node, what)
            return f"__pe.fn.{fname}({', '.join(js_args)})"

        if fname in EXCEPTIONS:
            self._use_py("exc")
            return f'__pe.py.exc("{fname}", [{", ".join(self._plain_args(node, what))}])'

        if fname == "sorted":
            self._use_py("sorted")
            if len(node.args) != 1:
                raise self._fail("sorted() takes one iterable (and key=, reverse=)", node)
            it_js = self.emit_expr(node.args[0])
            key_js = "null"
            rev_js = "false"
            for kw in node.keywords:
                if kw.arg == "key":
                    key_js = self.emit_expr(kw.value)
                elif kw.arg == "reverse":
                    rev_js = self.emit_expr(kw.value)
                else:
                    raise self._fail(f"sorted() has no parameter {kw.arg}", kw.value)
            return f"__pe.py.sorted({it_js}, {key_js}, {rev_js})"

        if fname in ("min", "max") and node.keywords:
            helper = fname + "kw"
            self._use_py(helper)
            key_js, dflt_js = "null", "undefined"
            for kw in node.keywords:
                if kw.arg == "key":
                    key_js = self.emit_expr(kw.value)
                elif kw.arg == "default":
                    dflt_js = self.emit_expr(kw.value)
                else:
                    raise self._fail(f"{fname}() has no parameter {kw.arg}", kw.value)
            return f"__pe.py.{helper}([{', '.join(self._plain_args(ast.Call(func=node.func, args=node.args, keywords=[]), what))}], {key_js}, {dflt_js})"

        if fname == "dict" and node.keywords:
            self._use_py("dict_lit")
            pairs = []
            for kw in node.keywords:
                if kw.arg is None:
                    self._use_py("items")
                    pairs.append(f"...__pe.py.items({self.emit_expr(kw.value)})")
                else:
                    pairs.append(f"[{json.dumps(kw.arg)}, {self.emit_expr(kw.value)}]")
            if node.args:
                self._use_py("dict")
                self._use_py("items")
                pairs.insert(0, f"...__pe.py.items(__pe.py.dict({self.emit_expr(node.args[0])}))")
            return f"__pe.py.dict_lit([{', '.join(pairs)}])"

        if fname == "print":
            self._use_py("str")
            args = self._plain_args(node, what)
            return f"console.log([{', '.join(args)}].map(__pe.py.str).join(' '))"

        if fname == "isinstance":
            if len(node.args) != 2 or node.keywords:
                raise self._fail("isinstance() takes a value and a type (or a tuple of types)", node)
            self._use_py("isinstance")
            return f"__pe.py.isinstance({self.emit_expr(node.args[0])}, {json.dumps(self._isinstance_types(node.args[1]))})"

        if fname in ("hex", "oct", "bin"):
            self._use_py("fmt")
            args = self._plain_args(node, what)
            if len(args) != 1:
                raise self._fail(f"{what} takes one argument", node)
            return f'__pe.py.fmt({args[0]}, "#{fname[0] if fname != "hex" else "x"}")'

        if fname in BUILTIN_MAP:
            helper = BUILTIN_MAP[fname]
            self._use_py(helper)
            if node.keywords:
                if fname not in BUILTIN_PARAMS:
                    raise self._fail(f"keyword arguments to {what} aren't supported in browser code", node.keywords[0].value)
                js_args = self._positional(node, BUILTIN_PARAMS[fname], what)
            else:
                js_args = self._plain_args(node, what)
            return f"__pe.py.{helper}({', '.join(js_args)})"

        if fname in JS_NEW_CLASSES:
            return f"new {fname}({', '.join(self._plain_args(node, what))})"

        if fname in BROWSER_GLOBALS:
            return f"{fname}({', '.join(self._plain_args(node, what))})"

        if self._flow_value(fname) is not None or fname in self._module_consts or fname in self._derived_vars or fname in self._prop_vars or fname in self._state_vars:
            callee = self.emit_expr(node.func)
            return f"({callee})({', '.join(self._plain_args(node, what))})"

        raise self._fail(self._unknown_call(fname), node)

    def _unknown_call(self, fname: str) -> str:
        if fname in self._unavailable:
            return self._unavailable[fname]
        if fname in self._component_names:
            return f"{fname} is a component: render it as <{fname} /> instead of calling it in browser code"
        if fname[:1].islower() or fname[:1] == "_":
            return (
                f"{fname}() isn't a function of this file or a builtin the browser has: browser code can call this "
                "file's functions (a handler's call becomes an RPC; markup's runs in the browser) and the builtins "
                "docs/browser-stdlib.md lists. A function from another file or module is a server function: call "
                "it from one in this file"
            )
        return f"{fname}() isn't available in browser code"

    def _isinstance_types(self, node: ast.expr) -> list[str]:
        elts = node.elts if isinstance(node, ast.Tuple) else [node]
        out: list[str] = []
        for el in elts:
            if isinstance(el, ast.Name) and el.id in ISINSTANCE_TYPES:
                out.append(ISINSTANCE_TYPES[el.id])
            elif isinstance(el, ast.Name) and el.id in CATCHABLE:
                out.append(el.id)
            elif (
                isinstance(el, ast.Call) and isinstance(el.func, ast.Name) and el.func.id == "type"
                and len(el.args) == 1 and isinstance(el.args[0], ast.Constant) and el.args[0].value is None
            ):
                out.append("NoneType")
            else:
                raise self._fail(
                    "isinstance() in browser code takes int, float, str, bool, list, tuple, dict, type(None) or a "
                    f"builtin exception class: not {ast.unparse(el)}", el
                )
        return out

    def _emit_method_call(self, node: ast.Call) -> str:
        func = node.func
        assert isinstance(func, ast.Attribute)
        m = func.attr
        recv_node = func.value
        what = f".{m}()"

        if self._is_dom_receiver(recv_node):
            recv_js = self.emit_expr(recv_node)
            return f"{recv_js}.{m}({', '.join(self._plain_args(node, what))})"

        if m == "format" and isinstance(recv_node, (ast.Constant, ast.JoinedStr, ast.Name, ast.Attribute, ast.Subscript, ast.Call)):
            self._use_py("sformat")
            recv_js = self.emit_expr(recv_node)
            args = [self.emit_expr(a) for a in node.args if not isinstance(a, ast.Starred)]
            if any(isinstance(a, ast.Starred) for a in node.args) or any(kw.arg is None for kw in node.keywords):
                raise self._fail("*args and **kwargs in str.format() aren't supported in browser code", node)
            kws = ", ".join(f"{json.dumps(kw.arg)}: {self.emit_expr(kw.value)}" for kw in node.keywords)
            return f"__pe.py.sformat({recv_js}, [{', '.join(args)}], {{ {kws} }})"

        if m == "sort":
            if node.args:
                raise self._fail("list.sort() takes only key= and reverse=", node)
            self._use_py("sort")
            key_js, rev_js = "null", "false"
            for kw in node.keywords:
                if kw.arg == "key":
                    key_js = self.emit_expr(kw.value)
                elif kw.arg == "reverse":
                    rev_js = self.emit_expr(kw.value)
                else:
                    raise self._fail(f"list.sort() has no parameter {kw.arg}", kw.value)
            return f"__pe.py.sort({self.emit_expr(recv_node)}, {key_js}, {rev_js})"

        if m in METHODS:
            helper, params = METHODS[m]
            self._use_py(helper)
            recv_js = self.emit_expr(recv_node)
            js_args = self._positional(node, params, what)
            return f"__pe.py.{helper}({', '.join([recv_js, *js_args])})"

        if m in PYTHON_ONLY_METHODS:
            raise self._fail(f"{what} isn't available in browser code (sets are lists there, see docs/browser-stdlib.md)", node)

        recv_js = self.emit_expr(recv_node)
        return f"{recv_js}.{m}({', '.join(self._plain_args(node, what))})"

    def _is_dom_receiver(self, node: ast.AST) -> bool:
        cur = node
        while isinstance(cur, ast.Attribute):
            if cur.attr in ("target", "currentTarget", "dataTransfer", "classList", "style", "dataset", "headers", "files"):
                return True
            cur = cur.value
        if isinstance(cur, ast.Name):
            if cur.id in self._dom_vars:
                return True
            if cur.id in BROWSER_GLOBALS and cur.id not in self.locals:
                return True
        if isinstance(cur, ast.Call) and isinstance(cur.func, ast.Name) and cur.func.id in JS_NEW_CLASSES:
            return True
        return False
