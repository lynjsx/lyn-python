"""What Python itself says about a .lynpy file once Lyn has compiled it, for `lynpy lsp`.

Lyn's compiler turns the file into a Python module (CompiledFile.python_code). This compiles that module with
compile(), as `lynpy serve` does when it loads the file, and looks at its names the way pyflakes does: a name that
no scope of the module binds, that isn't a builtin, an import or one of the helpers Lyn puts in every compiled file
is what Python would raise NameError for when the line runs. Both are reported at the .lynpy line the code came
from (the `# lyn:line=a:b` marks of the compiled code), with Python's own wording.

Nothing is reported for code Lyn writes itself (the imports every compiled file starts with, `__lyn...` names).
A star import of a module other than Lyn's own turns the name check off: any name could come from it.
"""

from __future__ import annotations

import ast
import builtins
import importlib
import io
import re
import tokenize
import warnings
from typing import Any, Iterable

from ..compiler.py_emitter import line_table

# Names a module has without binding them
_MODULE_NAMES = frozenset(
    {"__name__", "__file__", "__doc__", "__spec__", "__loader__", "__package__", "__builtins__", "__path__",
     "__cached__", "__annotations__", "__dict__"}
)
_CLASS_NAMES = frozenset({"__module__", "__qualname__", "__class__"})
_BUILTINS = frozenset(dir(builtins))
_LYN_NAME_RE = re.compile(r"^__(?:lyn|Lyn|LYN)")


def _browser_globals() -> frozenset[str]:
    """window, document, alert()...: a helper that runs in the browser may use them (see py_to_js)."""
    try:
        from ..compiler.py_to_js import BROWSER_GLOBALS

        return BROWSER_GLOBALS
    except Exception:  # noqa: BLE001 - only a smaller list of known names
        return frozenset()


def _star_names(module: str) -> frozenset[str] | None:
    """The names `from module import *` gives, for Lyn's own modules; None when they can't be known."""
    if module != "lyn" and not module.startswith("lyn."):
        return None
    try:
        mod = importlib.import_module(module)
    except Exception:  # noqa: BLE001
        return None
    names = getattr(mod, "__all__", None)
    if names is None:
        names = [n for n in vars(mod) if not n.startswith("_")]
    return frozenset(str(n) for n in names)


class _Scope:
    __slots__ = ("kind", "bound", "globals", "parent")

    def __init__(self, kind: str, parent: "_Scope | None") -> None:
        self.kind = kind  # module, function, class, comprehension
        self.bound: set[str] = set()
        self.globals: set[str] = set()
        self.parent = parent


def _targets(node: ast.AST) -> Iterable[str]:
    """The names a pattern of a `match` case binds."""
    for n in ast.walk(node):
        if isinstance(n, (ast.MatchAs, ast.MatchStar)) and n.name:
            yield n.name
        elif isinstance(n, ast.MatchMapping) and n.rest:
            yield n.rest


class _Binder(ast.NodeVisitor):
    """The names one scope binds: the statements of its body, without going into the scopes nested in it (their
    names, defaults and decorators are the outer scope's, as are the targets of := in a comprehension)."""

    def __init__(self, scope: _Scope, module: _Scope) -> None:
        self.scope = scope
        self.module = module
        self.star_unknown = False

    def bind(self, name: str) -> None:
        (self.module if name in self.scope.globals else self.scope).bound.add(name)

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, (ast.Store, ast.Del)):
            self.bind(node.id)

    def visit_Global(self, node: ast.Global) -> None:
        self.scope.globals.update(node.names)
        self.module.bound.update(node.names)

    def visit_Nonlocal(self, node: ast.Nonlocal) -> None:
        pass  # bound where they are declared

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self.bind(alias.asname or alias.name.split(".")[0])

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        for alias in node.names:
            if alias.name == "*":
                names = _star_names(node.module or "") if not node.level else None
                if names is None:
                    self.star_unknown = True
                else:
                    self.scope.bound.update(names)
            else:
                self.bind(alias.asname or alias.name)

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        if node.name:
            self.bind(node.name)
        self.generic_visit(node)

    def visit_match_case(self, node: ast.AST) -> None:
        for name in _targets(node.pattern):  # type: ignore[attr-defined]
            self.bind(name)
        self.generic_visit(node)

    def _outer_parts(self, node: ast.AST) -> None:
        for d in getattr(node, "decorator_list", []):
            self.visit(d)
        args = getattr(node, "args", None)
        if isinstance(args, ast.arguments):
            for d in [*args.defaults, *[k for k in args.kw_defaults if k is not None]]:
                self.visit(d)

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.bind(node.name)
        self._outer_parts(node)

    visit_AsyncFunctionDef = visit_FunctionDef  # type: ignore[assignment]

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self.bind(node.name)
        self._outer_parts(node)
        for b in [*node.bases, *[k.value for k in node.keywords]]:
            self.visit(b)

    def visit_Lambda(self, node: ast.Lambda) -> None:
        self._outer_parts(node)

    def _comprehension(self, node: ast.AST) -> None:
        # Only `:=` binds here; the loop targets are the comprehension's own
        for n in ast.walk(node):
            if isinstance(n, ast.NamedExpr) and isinstance(n.target, ast.Name):
                self.bind(n.target.id)

    visit_ListComp = visit_SetComp = visit_DictComp = visit_GeneratorExp = _comprehension  # type: ignore[assignment]


class NameChecker:
    """Finds the names a module uses that nothing binds: [(generated line, column, name)]."""

    def __init__(self, tree: ast.Module) -> None:
        self._tree = tree
        self._browser = _browser_globals()
        self.undefined: list[tuple[int, int, str]] = []
        self.star_unknown = False
        self._module = _Scope("module", None)
        self._catches_name_error = 0

    def check(self) -> list[tuple[int, int, str]]:
        self._bind(self._module, self._tree.body)
        if self.star_unknown:
            return []
        self._uses(self._module, self._tree.body)
        return self.undefined

    def _bind(self, scope: _Scope, body: Iterable[ast.AST]) -> None:
        binder = _Binder(scope, self._module)
        for st in body:
            binder.visit(st)
        self.star_unknown = self.star_unknown or binder.star_unknown

    def _known(self, scope: _Scope, name: str) -> bool:
        if name in _BUILTINS or name in _MODULE_NAMES or _LYN_NAME_RE.match(name):
            return True
        s: _Scope | None = scope
        first = True
        in_function = False
        while s is not None:
            # A class body's names are seen in the class body only, not in the functions defined in it
            if (first or s.kind != "class") and name in s.bound:
                return True
            if s.kind == "class" and first and name in _CLASS_NAMES:
                return True
            if s.kind in ("function", "comprehension"):
                in_function = True
                if name == "__class__":
                    return True
            first = False
            s = s.parent
        return in_function and name in self._browser

    def _use(self, scope: _Scope, node: ast.Name) -> None:
        if self._catches_name_error or self._known(scope, node.id):
            return
        self.undefined.append((node.lineno, node.col_offset, node.id))

    def _uses(self, scope: _Scope, nodes: Iterable[ast.AST | None]) -> None:
        for node in nodes:
            if node is not None:
                self._visit(scope, node)

    def _visit(self, scope: _Scope, node: ast.AST) -> None:
        if isinstance(node, ast.Name):
            if isinstance(node.ctx, ast.Load):
                self._use(scope, node)
            return
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            args = node.args
            self._uses(scope, getattr(node, "decorator_list", []))
            self._uses(scope, [*args.defaults, *args.kw_defaults])
            inner = _Scope("function", scope)
            for a in [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg]:
                if a is not None:
                    inner.bound.add(a.arg)
            inner.bound.update(p.name for p in getattr(node, "type_params", []) or [])
            body = node.body if isinstance(node.body, list) else [node.body]
            # (annotations aren't evaluated: every compiled file has `from __future__ import annotations`)
            self._bind(inner, body)
            self._uses(inner, body)
            return
        if isinstance(node, ast.ClassDef):
            self._uses(scope, node.decorator_list)
            self._uses(scope, [*node.bases, *[k.value for k in node.keywords]])
            inner = _Scope("class", scope)
            inner.bound.update(p.name for p in getattr(node, "type_params", []) or [])
            self._bind(inner, node.body)
            self._uses(inner, node.body)
            return
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            gens = node.generators
            self._visit(scope, gens[0].iter)  # the first iterable is evaluated outside
            inner = _Scope("comprehension", scope)
            for g in gens:
                for n in ast.walk(g.target):
                    if isinstance(n, ast.Name):
                        inner.bound.add(n.id)
            for i, g in enumerate(gens):
                if i:
                    self._visit(inner, g.iter)
                self._uses(inner, g.ifs)
            elts = [node.key, node.value] if isinstance(node, ast.DictComp) else [node.elt]
            self._uses(inner, elts)
            return
        if isinstance(node, ast.AnnAssign):
            self._uses(scope, [node.target, node.value])
            return
        if isinstance(node, ast.arg):
            return
        if isinstance(node, (ast.Try, getattr(ast, "TryStar", ast.Try))):
            catches = any(_catches_name_error(h.type) for h in node.handlers)
            self._catches_name_error += catches
            self._uses(scope, node.body)
            self._catches_name_error -= catches
            self._uses(scope, [*node.handlers, *node.orelse, *node.finalbody])
            return
        for child in ast.iter_child_nodes(node):
            self._visit(scope, child)


def _catches_name_error(t: ast.expr | None) -> bool:
    """`except NameError:` around a use: the code expects that the name may not be there (as pyflakes reads it)."""
    names = list(t.elts) if isinstance(t, ast.Tuple) else [t]
    return any(isinstance(n, ast.Name) and n.id == "NameError" for n in names)


def _diag(line: int, col: int, end_col: int, message: str, severity: int = 1) -> dict[str, Any]:
    line, col = max(0, line - 1), max(0, col)
    return {
        "range": {"start": {"line": line, "character": col}, "end": {"line": line, "character": max(end_col, col + 1)}},
        "severity": severity,
        "source": "python",
        "message": message,
    }


class _Places:
    """Where a name is written in the .lynpy file: its Python code and the {expressions} of its markup (the code
    that is compiled into the module; the on...={} handlers run in the browser and are checked by Lyn)."""

    def __init__(self, source: str, file: str) -> None:
        self._raw = source.split("\n")
        self._by_name: dict[str, list[tuple[int, int]]] = {}
        try:
            from ..compiler.analyzer import EVENT_ATTR_RE, Analyzer
            from ..compiler.jsx_ast import ComponentNode, ElementNode, ExprNode, FragmentNode

            analysis = Analyzer(source, file=file).analyze()
        except Exception:  # noqa: BLE001 - places are a nicety: the line of the statement is used then
            return
        self._add(analysis.python_source, 1, None)

        def walk(n: Any) -> None:
            if isinstance(n, ExprNode):
                self._add(n.code, n.line, n.col)
            if isinstance(n, (ElementNode, ComponentNode)):
                for a in n.attrs:
                    if a.kind == "expr" and not EVENT_ATTR_RE.match(a.name):
                        self._add(str(a.value), a.line, a.col)
            if isinstance(n, (ElementNode, ComponentNode, FragmentNode)):
                for c in n.children:
                    walk(c)

        for node in analysis.jsx_nodes:
            walk(node)
        for places in self._by_name.values():
            places.sort()

    def _add(self, code: str, line: int, col: int | None) -> None:
        if col is not None:  # a piece of markup: find the line its code starts on
            first = code.split("\n", 1)[0].strip()
            for ln in range(line, min(line + 5, len(self._raw)) + 1):
                if first and first in self._raw[ln - 1]:
                    line = ln
                    break
        try:
            tokens = list(tokenize.generate_tokens(io.StringIO("(" + code + "\n)\n" if col is not None else code).readline))
        except (tokenize.TokenError, SyntaxError, IndentationError):
            return
        prev = None
        for tok in tokens:
            if tok.type == tokenize.NAME and not (prev is not None and prev.type == tokenize.OP and prev.string == "."):
                ln = line + tok.start[0] - 1
                self._by_name.setdefault(tok.string, []).append((ln, self._column(ln, tok.string, tok.start[1])))
            if tok.type not in (tokenize.NL, tokenize.NEWLINE, tokenize.COMMENT, tokenize.INDENT, tokenize.DEDENT):
                prev = tok

    def _column(self, line: int, name: str, near: int) -> int:
        if not 1 <= line <= len(self._raw):
            return near
        found = [m.start() for m in re.finditer(rf"(?<![\w.]){re.escape(name)}(?!\w)", self._raw[line - 1])]
        return min(found, key=lambda c: abs(c - near)) if found else near

    def take(self, name: str, line: int, lines: tuple[int, int] | None, used: set[tuple[int, int]]) -> tuple[int, int] | None:
        """The place of a use of `name` that the code at `line` (in lines a..b) has: one on that line, else the
        first one in a..b, else the nearest one; each place once."""
        places = [p for p in self._by_name.get(name, []) if p not in used]
        if not places:
            places = self._by_name.get(name, [])
        if not places:
            return None
        on_line = [p for p in places if p[0] == line]
        inside = [p for p in places if lines is not None and lines[0] <= p[0] <= lines[1]]
        best = (on_line or inside or sorted(places, key=lambda p: abs(p[0] - line)))[0]
        used.add(best)
        return best


def host_diagnostics(python_code: str, source: str, file: str) -> list[dict[str, Any]]:
    """Python's errors and warnings for the compiled module of a .lynpy file, at the file's lines."""
    table = line_table(python_code)

    def where(gen_line: int) -> tuple[int, tuple[int, int] | None]:
        return table[min(max(gen_line, 1), len(table)) - 1] if table else (gen_line, None)

    out: list[dict[str, Any]] = []
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        try:
            compile(python_code, file, "exec", dont_inherit=True)
        except SyntaxError as exc:
            line, lines = where(exc.lineno or 1)
            if lines is None:
                return []  # Lyn's own code
            out.append(_syntax(exc.msg, line, source))
            return _in_utf16(out, source)
        except (ValueError, OverflowError, RecursionError, MemoryError):
            return []
    for w in caught:
        # (an invalid escape such as "\d" is a DeprecationWarning before Python 3.12)
        if issubclass(w.category, (SyntaxWarning, DeprecationWarning)):
            line, lines = where(int(w.lineno or 1))
            if lines is not None:
                d = _syntax(str(w.message), line, source)
                d["severity"] = 2
                out.append(d)

    tree = ast.parse(python_code, filename=file)
    undefined = NameChecker(tree).check()
    if undefined:
        places = _Places(source, file)
        used: set[tuple[int, int]] = set()
        seen: set[tuple[int, int, str]] = set()
        for gen_line, _col, name in undefined:
            line, lines = where(gen_line)
            if lines is None:
                continue
            place = places.take(name, line, lines, used)
            ln, col = place if place is not None else (line, _indent(source, line))
            if (ln, col, name) in seen:
                continue
            seen.add((ln, col, name))
            out.append(_diag(ln, col, col + len(name), f"name '{name}' is not defined"))
    return _in_utf16(out, source)


def _in_utf16(diags: list[dict[str, Any]], source: str) -> list[dict[str, Any]]:
    """The columns above count characters; LSP counts UTF-16 units, two for a character past U+FFFF (an emoji)."""
    lines = source.split("\n")
    for d in diags:
        for end in ("start", "end"):
            pos = d["range"][end]
            text = lines[pos["line"]] if pos["line"] < len(lines) else ""
            pos["character"] = len(text[: pos["character"]].encode("utf-16-le")) // 2 + max(0, pos["character"] - len(text))
    return diags


def _indent(source: str, line: int) -> int:
    lines = source.split("\n")
    text = lines[line - 1] if 1 <= line <= len(lines) else ""
    return len(text) - len(text.lstrip())


def _syntax(message: str, line: int, source: str) -> dict[str, Any]:
    lines = source.split("\n")
    text = lines[line - 1] if 1 <= line <= len(lines) else ""
    return _diag(line, _indent(source, line), len(text.rstrip()), message)
