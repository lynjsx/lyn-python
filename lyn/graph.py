"""The component graph Lyn Studio draws (`GET /_lyn/studio/api/graph`).

Every component of the project with its props, the components it renders (and the props it passes them), the pages
and layouts, and the contexts each component reads or writes: `context("key", default)` and the server's
`ContextStore.read/write("key")`, which fill the same keys. Built from the compiler's own parse (Analyzer, the JSX
parser's nodes and Python's ast) of each .lynpy file, so a file that doesn't parse is listed in `problems` and the rest
is still drawn.
"""

from __future__ import annotations

import ast
import os
import re
from typing import Any, Callable

from .compiler.analyzer import Analyzer, ComponentDef, FileAnalysis, ParamDef
from .compiler.jsx_ast import AttrNode, ComponentNode, ElementNode, ExprNode, FragmentNode
from .errors import CompileError

# Where the JSX parser left a tag that sits inside a Python expression (an attribute value, a {...} child)
_NESTED_JSX = re.compile(r"__lyn_jsx__\((\d+)\)")
# In-place changes of a list, dict or set: a handler that calls one changes the context
_MUTATORS = frozenset(
    {"append", "extend", "insert", "remove", "pop", "clear", "sort", "reverse", "update", "setdefault", "popitem", "add", "discard"}
)


def build_graph(project: Any) -> dict[str, Any]:
    cfg = project.config
    pages_dir = cfg.pages_path
    files = project._discover_files()

    problems: list[dict[str, Any]] = []
    analysed: list[tuple[str, FileAnalysis]] = []
    for path in files:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                source = fh.read()
            analysed.append((path, Analyzer(source, file=path).analyze()))
        except CompileError as exc:
            problems.append({"file": project.rel_path(path), "line": exc.line, "message": exc.raw_message})
        except (OSError, UnicodeDecodeError, ValueError, RecursionError) as exc:
            problems.append({"file": project.rel_path(path), "line": 0, "message": str(exc)})

    def cid(path: str, name: str) -> str:
        return f"{_display(project, path)}:{name}"

    # The components a tag can name: the same file first, then by name in the whole app (as
    # ComponentContext.call_component and Project.resolve_component find them at runtime)
    by_name: dict[str, str] = {}
    for path, fa in analysed:
        for comp in fa.components:
            by_name[comp.name] = cid(path, comp.name)

    # Pages and layouts, as Project._rebuild_tables finds them
    layouts_by_dir: dict[str, str] = {}
    for path, fa in analysed:
        if pages_dir and path.startswith(pages_dir + os.sep):
            for comp in fa.components:
                if comp.name == "Layout":
                    layouts_by_dir[os.path.dirname(path)] = cid(path, comp.name)
    layout_ids = set(layouts_by_dir.values())

    def layouts_for(path: str) -> list[str]:
        out: list[str] = []
        cur = os.path.dirname(path)
        while True:
            if cur in layouts_by_dir:
                out.insert(0, layouts_by_dir[cur])
            parent = os.path.dirname(cur)
            if cur == pages_dir or parent == cur:
                break
            cur = parent
        return out

    contexts: dict[str, dict[str, Any]] = {}

    def use_context(key: str, who: str, access: str, default: str | None = None) -> None:
        ctx_id = "client:" + key
        entry = contexts.setdefault(
            ctx_id, {"id": ctx_id, "key": key, "kind": "client", "default": None, "readers": [], "writers": []}
        )
        if default is not None and entry["default"] is None:
            entry["default"] = default
        bucket = entry["writers" if access == "write" else "readers"]
        if who not in bucket:
            bucket.append(who)

    components: list[dict[str, Any]] = []
    for path, fa in analysed:
        in_pages = bool(pages_dir and path.startswith(pages_dir + os.sep))
        own = {c.name for c in fa.components}

        def resolve(tag: str, own: set[str] = own, path: str = path) -> str | None:
            if tag in own:
                return cid(path, tag)
            return by_name.get(tag) or by_name.get(tag.split(".")[-1])

        # Server code in plain functions (middleware helpers, server functions) that fills a context
        for fn in fa.functions:
            for key, access in _context_store_uses(fn.ast_node):
                use_context(key, cid(path, fn.name), access)

        for comp in fa.components:
            ident = cid(path, comp.name)
            route: str | None = None
            if in_pages and comp.name == "NotFound":
                route = "/*"
            elif comp.name != "Layout" or not in_pages:
                if comp.route is not None:
                    route = comp.route.path
                elif in_pages and pages_dir:
                    route = project._derive_page_pattern(path, pages_dir, comp)
            kind = "page" if route else ("layout" if ident in layout_ids else "component")

            renders, markup_code = _markup(comp, fa, resolve)
            # The component's body, and the Python in its markup (an onClick={lambda: ...} is there, not in the body)
            trees: list[ast.AST] = [comp.ast_node, *markup_code]
            uses: dict[str, dict[str, Any]] = {}
            for cv in comp.context_vars:
                key = _literal(cv.key_node, cv.key_code)
                writes = any(_writes_variable(t, cv.name, cv.line) for t in trees)
                use_context(key, ident, "read", cv.default_code if cv.default_node is not None else None)
                if writes:
                    use_context(key, ident, "write")
                uses["client:" + key] = {
                    "id": "client:" + key, "key": key, "kind": "client",
                    "access": "write" if writes else "read", "variable": cv.name,
                }
            for key, access in [u for t in trees for u in _context_store_uses(t)]:
                use_context(key, ident, access)
                entry = uses.setdefault("client:" + key, {"id": "client:" + key, "key": key, "kind": "client", "access": "read"})
                if access == "write":
                    entry["access"] = "write"

            components.append(
                {
                    "id": ident,
                    "name": comp.name,
                    "file": _display(project, path),
                    "line": comp.line,
                    "kind": kind,
                    "route": route,
                    "layouts": layouts_for(path) if kind == "page" and in_pages else [],
                    "props": [_prop(p) for p in comp.params],
                    "renders": renders,
                    "contexts": list(uses.values()),
                }
            )

    # What the bootstrap file (its middleware) puts in a context
    boot = cfg.bootstrap_path
    if boot and os.path.isfile(boot):
        try:
            with open(boot, "r", encoding="utf-8") as fh:
                tree = ast.parse(fh.read(), filename=boot)
            for key, access in _context_store_uses(tree):
                use_context(key, _display(project, boot), access)
        except (OSError, UnicodeDecodeError, ValueError, SyntaxError) as exc:
            problems.append({"file": _display(project, boot), "line": getattr(exc, "lineno", 0) or 0, "message": str(exc)})

    components.sort(key=lambda c: (c["file"], c["line"]))
    return {
        "components": components,
        "contexts": [contexts[k] for k in sorted(contexts)],
        "problems": problems,
    }


def _display(project: Any, path: str) -> str:
    return project.rel_path(path).replace(os.sep, "/")


def _literal(node: ast.AST | None, code: str) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return code


def _prop(p: ParamDef) -> dict[str, Any]:
    name = {"rest": "*", "keyrest": "**"}.get(p.kind, "") + p.name
    return {
        "name": name,
        "type": p.annotation or "",
        "required": p.kind in ("req", "keyreq"),
        "default": p.default_code,
    }


def _markup(
    comp: ComponentDef, fa: FileAnalysis, resolve: Callable[[str], str | None]
) -> tuple[list[dict[str, Any]], list[ast.AST]]:
    """One entry per component tag in the component's markup, nested ones (in attributes and {...}) included; and the
    Python expressions of that markup, parsed (event handlers, values)."""
    out: list[dict[str, Any]] = []
    code_trees: list[ast.AST] = []
    seen: set[int] = set()

    def visit_code(code: Any) -> None:
        if isinstance(code, str):
            try:
                code_trees.append(ast.parse("(" + code.strip() + "\n)", mode="eval"))
            except (SyntaxError, ValueError):
                pass  # (the compiler parsed it as part of the file; alone it is no expression)
            for m in _NESTED_JSX.finditer(code):
                visit_id(int(m.group(1)))

    def visit_id(jid: int) -> None:
        if jid in seen or not 0 <= jid < len(fa.jsx_nodes):
            return
        seen.add(jid)
        visit(fa.jsx_nodes[jid])

    def visit(node: Any) -> None:
        if isinstance(node, ExprNode):
            visit_code(node.code)
            return
        if not isinstance(node, (ComponentNode, ElementNode, FragmentNode)):
            return
        attrs: list[AttrNode] = list(getattr(node, "attrs", []))
        if isinstance(node, ComponentNode):
            props = [a.name for a in attrs]
            if node.children:
                props.append("children")
            out.append({
                "component": resolve(node.name),
                "tag": node.name,
                "props": list(dict.fromkeys(props)),
                "line": node.line,
            })
        for a in attrs:
            if a.kind == "expr":
                visit_code(a.value)
        for child in node.children:
            visit(child)

    for n in ast.walk(comp.ast_node):
        if (
            isinstance(n, ast.Call)
            and isinstance(n.func, ast.Name)
            and n.func.id == "__lyn_jsx__"
            and n.args
            and isinstance(n.args[0], ast.Constant)
            and isinstance(n.args[0].value, int)
        ):
            visit_id(n.args[0].value)
    return out, code_trees


def _writes_variable(def_node: ast.FunctionDef, name: str, declared_at: int) -> bool:
    """Whether code in the component (an event handler, a lambda) changes `name` after its `name = context(...)`:
    assigns it (`=`, `+=`, `:=`), an item or attribute of it, deletes one, or changes it in place (`name.append(x)`)."""
    for n in ast.walk(def_node):
        target: ast.AST | None = None
        if isinstance(n, ast.Assign):
            for t in n.targets:
                for el in _targets(t):
                    if _is_name(el, name) and n.lineno != declared_at or _base_is(el, name):
                        return True
            continue
        if isinstance(n, (ast.AugAssign, ast.AnnAssign)) and n.value is not None:
            target = n.target
        elif isinstance(n, ast.NamedExpr):
            target = n.target
        elif isinstance(n, ast.Delete):
            if any(_base_is(t, name) for t in n.targets):
                return True
        elif (
            isinstance(n, ast.Call)
            and isinstance(n.func, ast.Attribute)
            and n.func.attr in _MUTATORS
            and _is_name(n.func.value, name)
        ):
            return True
        if target is not None and (_is_name(target, name) or _base_is(target, name)):
            return True
    return False


def _targets(t: ast.AST) -> list[ast.AST]:
    if isinstance(t, (ast.Tuple, ast.List)):
        return [x for el in t.elts for x in _targets(el)]
    if isinstance(t, ast.Starred):
        return _targets(t.value)
    return [t]


def _is_name(node: ast.AST, name: str) -> bool:
    return isinstance(node, ast.Name) and node.id == name


def _base_is(node: ast.AST, name: str) -> bool:
    """`name[...]`, `name.x`, `name[a][b]`: a store into what `name` holds."""
    if not isinstance(node, (ast.Subscript, ast.Attribute)):
        return False
    base = node.value
    while isinstance(base, (ast.Subscript, ast.Attribute)):
        base = base.value
    return _is_name(base, name)


def _context_store_uses(tree: ast.AST) -> list[tuple[str, str]]:
    """[(key, read|write)] for each ContextStore.read/write("key") (or lyn.ContextStore...) with a literal key."""
    out: dict[tuple[str, str], None] = {}
    for n in ast.walk(tree):
        if not (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in ("read", "write")):
            continue
        owner = n.func.value
        owner_name = owner.id if isinstance(owner, ast.Name) else owner.attr if isinstance(owner, ast.Attribute) else ""
        if owner_name != "ContextStore" or not n.args:
            continue
        key = n.args[0]
        if isinstance(key, ast.Constant) and isinstance(key.value, str):
            out[(key.value, "write" if n.func.attr == "write" else "read")] = None
    return list(out)


__all__ = ["build_graph"]
