"""AST-based analyzer for .lynpy files using Python's built-in `ast` module.

- Distinguishes Components (Capitalized `def`) vs helpers / Server Functions (lowercase `def`)
- Extracts `@route`, `@auth`, `@rate_limit`, `@service` decorators (and bare DSL calls above `def`)
- Extracts reactive `state()`, `context()`, `live()`, `call()`, derived locals, local handlers
  (both nested `def` and `lambda`), and reactive `Page.title/head/meta/redirect/path`
- Classifies pure browser helpers (`can_run_in_browser`) vs server RPCs (`called_from_handlers`)
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field
from typing import Any

from ..errors import CompileError
from .flow import Base, Flow, Leaf, Reader, branches_as_ifs, in_scope, plain_assignments, stored_names
from .jsx_ast import AttrNode, ComponentNode, ElementNode, ExprNode, FragmentNode
from .jsx_parser import JsxParser
from .py_to_js import EXCEPTIONS

EVENT_ATTR_RE = re.compile(r"^on[A-Z]")

SERVER_ONLY_NAMES: frozenset[str] = frozenset(
    {
        "open",
        "os",
        "sys",
        "pathlib",
        "Path",
        "sqlite3",
        "subprocess",
        "socket",
        "ssl",
        "smtplib",
        "urllib",
        "http",
        "shutil",
        "tempfile",
        "hashlib",
        "hmac",
        "secrets",
        "time",
        "datetime",
        "Env",
        "Db",
        "Cache",
        "Queue",
        "Schedule",
        "Storage",
        "Mail",
        "Auth",
        "Events",
        "Service",
        "Live",
        "LiveHub",
        "validate",
        "env",
        "dispatch_job",
        "job_progress",
        "emit_event",
        "live_notify",
    }
)

BROWSER_SAFE_BUILTINS: frozenset[str] = frozenset(
    {
        "abs",
        "all",
        "any",
        "bool",
        "dict",
        "enumerate",
        "filter",
        "float",
        "format",
        "int",
        "len",
        "list",
        "map",
        "max",
        "min",
        "range",
        "repr",
        "reversed",
        "round",
        "set",
        "sorted",
        "str",
        "sum",
        "tuple",
        "zip",
        "z_index",
        "z_index_next",
        "z_index_release",
        "is_allowed",
        "isAllowed",
        "navigate",
        "__lyn_jsx__",
        "ascii",
        "chr",
        "ord",
        "hex",
        "oct",
        "bin",
        "isinstance",
        "type",
        "print",
    }
    | EXCEPTIONS
)


def is_browser_pure_expr(node: ast.AST, known: set[str], browser_fns: set[str]) -> bool:
    """True when the browser can compute this expression by itself: it reads only `known` names (props,
    other locals the browser has), names it binds itself (comprehension targets, lambda parameters) and
    literals, and calls only browser-safe builtins, browser helpers and methods."""
    bound: set[str] = set()
    for n in ast.walk(node):
        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
            bound.add(n.id)
        elif isinstance(n, ast.arg):
            bound.add(n.arg)
    for n in ast.walk(node):
        if isinstance(n, (ast.Await, ast.Yield, ast.YieldFrom, ast.NamedExpr)):
            return False
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name):
            fname = n.func.id
            if fname not in BROWSER_SAFE_BUILTINS and fname not in browser_fns and fname not in bound:
                return False
        elif isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load):
            ident = n.id
            if ident in SERVER_ONLY_NAMES:
                return False
            if ident in known or ident in bound or ident in BROWSER_SAFE_BUILTINS or ident in browser_fns:
                continue
            if ident in ("True", "False", "None"):
                continue
            return False
    return True


# Decorators that keep somebody out. One the compiler can't read or place is an error: ignored, its target is public.
GUARD_NAMES = frozenset({"auth", "permission", "rate_limit", "middleware"})


@dataclass
class ParamDef:
    name: str
    kind: str  # "req" | "opt" | "rest" | "keyreq" | "keyopt" | "keyrest"
    default_code: str | None = None
    annotation: str | None = None


@dataclass
class StateVar:
    name: str
    init_node: ast.AST | None
    init_code: str
    line: int


@dataclass
class ContextVar:
    name: str
    key_code: str
    default_code: str
    key_node: ast.AST
    default_node: ast.AST | None
    line: int


@dataclass
class LiveVar:
    name: str
    channel_code: str | None
    init_code: str
    auto_expr_node: ast.AST | None
    line: int


# The values call() gives, in the order they are unpacked (`_` skips one). error_data and code are the browser
# runtime's errorData and code (call.js): what a failed response said beyond its message (a 422's per-field
# {"errors": {...}}), and the HTTP status of the last response.
CALL_SLOTS = ("data", "status", "error", "loading", "run", "progress", "error_data", "code")
# The reactive ones (run is a function), and the name call.js gives each
CALL_STATE_SLOTS = {"data": "data", "status": "status", "error": "error", "loading": "loading", "progress": "progress",
                    "error_data": "errorData", "code": "code"}


@dataclass
class CallSpec:
    vars: dict[str, str]
    target_node: ast.AST
    target_code: str
    options: dict[str, dict[str, Any]]
    is_callback: bool
    line: int


@dataclass
class DerivedVar:
    name: str
    expr_node: ast.AST
    expr_code: str
    line: int


@dataclass
class LocalHandler:
    name: str
    node: ast.AST  # ast.FunctionDef or ast.Lambda
    line: int


@dataclass
class PageBinding:
    kind: str  # "title" | "head" | "redirect"
    tree: Any  # what it shows: a value of compiler/flow.py (a Leaf, or a Cond per `if`)
    line: int


@dataclass
class RouteAnnotation:
    path: str
    methods: list[str] = field(default_factory=lambda: ["GET"])


@dataclass
class AuthAnnotation:
    ability: str | None = None


@dataclass
class RateLimitAnnotation:
    max: int = 60
    per: int = 60


@dataclass
class ServiceAnnotation:
    name: str = "default"


@dataclass
class PermissionAnnotation:
    key: str
    label: str = ""
    group: str = ""
    description: str = ""
    fallback: str = ""
    enforce: bool = True


@dataclass
class AdminAnnotation:
    hidden: bool = False


@dataclass
class ComponentDef:
    name: str
    params: list[ParamDef]
    ast_node: ast.FunctionDef
    line: int
    col: int
    state_vars: list[StateVar] = field(default_factory=list)
    context_vars: list[ContextVar] = field(default_factory=list)
    live_vars: list[LiveVar] = field(default_factory=list)
    call_specs: list[CallSpec] = field(default_factory=list)
    derived_vars: list[DerivedVar] = field(default_factory=list)
    # Locals assigned once from props or constants (not reactive): the browser recomputes the pure ones when a
    # reactive binding reads them, e.g. `step = max(1, row_height)` used in a list that scrolls.
    static_locals: list[DerivedVar] = field(default_factory=list)
    local_handlers: list[LocalHandler] = field(default_factory=list)
    page_bindings: list[PageBinding] = field(default_factory=list)
    uses_page_path: bool = False
    is_interactive: bool = False
    uses_blocks: bool = False
    uses_server: bool = False
    uses_nav: bool = False
    route: RouteAnnotation | None = None
    auth: AuthAnnotation | None = None
    rate_limit: RateLimitAnnotation | None = None
    service: ServiceAnnotation | None = None
    permissions: list[PermissionAnnotation] = field(default_factory=list)
    # What the body computes, through its ifs (interactive components only)
    flow: Flow | None = None


@dataclass
class FunctionDef:
    name: str
    params: list[ParamDef]
    ast_node: ast.FunctionDef
    line: int
    col: int
    route: RouteAnnotation | None = None
    auth: AuthAnnotation | None = None
    rate_limit: RateLimitAnnotation | None = None
    service: ServiceAnnotation | None = None
    permissions: list[PermissionAnnotation] = field(default_factory=list)
    admin: AdminAnnotation | None = None
    called_from_handlers: bool = False
    can_run_in_browser: bool = False


@dataclass
class FileAnalysis:
    file: str
    raw_source: str
    python_source: str
    jsx_nodes: list[Any]
    ast_tree: ast.Module
    components: list[ComponentDef]
    functions: list[FunctionDef]
    top_level_code: str
    # The module-level statements other than defs, in order (top_level_code is their source)
    top_level_stmts: list[ast.stmt] = field(default_factory=list)


class Analyzer:
    def __init__(self, source: str, file: str = "<eval>") -> None:
        self._raw = str(source)
        self._file = file
        self._py_src = ""
        self._jsx_nodes: list[Any] = []
        self._components: list[ComponentDef] = []
        self._functions: list[FunctionDef] = []
        self._module_names: set[str] = set()
        self._helpers: dict[str, ast.FunctionDef] = {}

    def analyze(self) -> FileAnalysis:
        parsed_jsx = JsxParser(self._raw, file=self._file).parse()
        self._py_src = parsed_jsx.python_source
        self._jsx_nodes = parsed_jsx.nodes

        try:
            tree = ast.parse(self._py_src, filename=self._file)
        except SyntaxError as exc:
            raise CompileError(
                exc.msg or "Python syntax error",
                file=self._file,
                line=exc.lineno or 1,
                col=exc.offset or 1,
            ) from exc
        self._check_markup_syntax()

        self._module_names = {name for name, _ in stored_names(tree.body)}
        self._helpers = {st.name: st for st in tree.body if isinstance(st, ast.FunctionDef)}
        top_level_stmts: list[ast.stmt] = []
        pending_route: RouteAnnotation | None = None
        pending_auth: AuthAnnotation | None = None
        pending_rate: RateLimitAnnotation | None = None
        pending_service: ServiceAnnotation | None = None
        pending_perms: list[ast.expr] = []
        pending_admin: AdminAnnotation | None = None
        loose_guard: ast.stmt | None = None  # a guard written as a statement, until the def it belongs to

        for stmt in tree.body:
            # Support bare top-level DSL statements right above def (route(...), auth(...), etc.)
            if isinstance(stmt, ast.Expr):
                ann = self._extract_annotation(stmt.value)
                if self._guard_name(stmt.value) is not None:
                    loose_guard = loose_guard or stmt
                    if self._guard_name(stmt.value) in ("permission", "middleware"):
                        self._extract_annotation(stmt.value)
                        # As a decorator of the def below: that is what checks it, wherever the def is used.
                        pending_perms.append(stmt.value)
                        continue
                if ann is not None:
                    if isinstance(ann, RouteAnnotation):
                        pending_route = ann
                    elif isinstance(ann, AuthAnnotation):
                        self._refuse_second("auth", pending_auth, stmt)
                        pending_auth = ann
                    elif isinstance(ann, RateLimitAnnotation):
                        self._refuse_second("rate_limit", pending_rate, stmt)
                        pending_rate = ann
                    elif isinstance(ann, ServiceAnnotation):
                        pending_service = ann
                    elif isinstance(ann, AdminAnnotation):
                        pending_admin = ann
                    continue

            if loose_guard is not None and not isinstance(stmt, ast.FunctionDef):
                self._refuse_loose_guard(loose_guard)

            if isinstance(stmt, ast.FunctionDef):
                loose_guard = None
                stmt.decorator_list[:0] = pending_perms
                self._check_nested_guards(stmt)
                dec_route, dec_auth, dec_rate, dec_service, dec_perms, dec_admin = self._extract_decorators(
                    stmt.decorator_list
                )
                route = dec_route or pending_route
                if dec_auth is not None:
                    self._refuse_second("auth", pending_auth, stmt)
                if dec_rate is not None:
                    self._refuse_second("rate_limit", pending_rate, stmt)
                auth = dec_auth or pending_auth
                rate = dec_rate or pending_rate
                service = dec_service or pending_service
                perms = dec_perms
                admin_ann = dec_admin or pending_admin
                pending_route = pending_auth = pending_rate = pending_service = None
                pending_perms = []
                pending_admin = None

                name = stmt.name
                params = self._extract_params(stmt.args)
                if name and name[0].isupper():
                    comp = self._analyze_component(stmt, name, params, route, auth, rate, service, perms)
                    self._components.append(comp)
                else:
                    fn = FunctionDef(
                        name=name,
                        params=params,
                        ast_node=stmt,
                        line=stmt.lineno,
                        col=stmt.col_offset + 1,
                        route=route,
                        auth=auth,
                        rate_limit=rate,
                        service=service,
                        permissions=perms,
                        admin=admin_ann,
                    )
                    self._functions.append(fn)
            else:
                pending_route = pending_auth = pending_rate = pending_service = None
                pending_perms = []
                pending_admin = None
                top_level_stmts.append(stmt)

        if loose_guard is not None:
            self._refuse_loose_guard(loose_guard)

        fn_by_name = {f.name: f for f in self._functions}
        for fn in self._functions:
            fn.can_run_in_browser = (
                fn.route is None
                and fn.auth is None
                and fn.service is None
                and fn.admin is None
                and not fn.permissions
                and fn.rate_limit is None
                # The browser's copy has no decorators: one that checks something would be skipped, its function readable.
                and all(self._is_cache_decorator(d) for d in fn.ast_node.decorator_list)
                and self._pure_browser_function(fn.ast_node, fn_by_name)
            )

        for comp in self._components:
            self._mark_handler_server_calls(comp, fn_by_name)
        for fn in self._functions:
            if fn.called_from_handlers and fn.name.startswith("_"):
                raise self._fail(
                    f"{fn.name}() is private (its name starts with _), but browser code calls it, which lets anyone call "
                    "it: give it another name, or call it from a server function that isn't private",
                    fn.ast_node,
                )

        top_code = "\n".join(self._slice(s) for s in top_level_stmts if self._slice(s))

        return FileAnalysis(
            file=self._file,
            raw_source=self._raw,
            python_source=self._py_src,
            jsx_nodes=self._jsx_nodes,
            ast_tree=tree,
            components=self._components,
            functions=self._functions,
            top_level_code=top_code,
            top_level_stmts=[s for s in top_level_stmts if self._slice(s)],
        )

    def _slice(self, node: ast.AST | None) -> str:
        if node is None:
            return ""
        seg = ast.get_source_segment(self._py_src, node)
        if seg is not None:
            return seg
        return ast.unparse(node)

    def _fail(self, message: str, node: ast.AST) -> CompileError:
        return CompileError(message, file=self._file, line=getattr(node, "lineno", 1), col=getattr(node, "col_offset", 0) + 1)

    @staticmethod
    def _guard_name(expr: ast.AST) -> str | None:
        """`auth`, `permission`, `rate_limit` or `middleware` when `expr` is that guard, with or without arguments."""
        func = expr.func if isinstance(expr, ast.Call) else expr
        return func.id if isinstance(func, ast.Name) and func.id in GUARD_NAMES else None

    @classmethod
    def has_middleware(cls, node: ast.FunctionDef) -> bool:
        return any(cls._guard_name(d) == "middleware" for d in node.decorator_list)

    @staticmethod
    def _is_cache_decorator(dec: ast.expr) -> bool:
        if isinstance(dec, ast.Attribute) and isinstance(dec.value, ast.Name) and dec.value.id == "functools":
            return dec.attr in ("cache", "lru_cache")
        return isinstance(dec, ast.Name) and dec.id in ("cache", "lru_cache")

    def _refuse_loose_guard(self, stmt: ast.stmt) -> None:
        raise self._fail(f"{self._slice(stmt)} protects nothing: write it directly above the def it belongs to", stmt)

    def _refuse_second(self, name: str, first: Any, node: ast.AST) -> None:
        if first is not None:
            raise self._fail(f"only one @{name} per function: the other one would be ignored", node)

    def _check_nested_guards(self, def_node: ast.FunctionDef) -> None:
        for n in ast.walk(def_node):
            if n is not def_node and isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for dec in n.decorator_list:
                    if self._guard_name(dec) is not None:
                        raise self._fail(
                            f"@{self._slice(dec)} does nothing on {n.name}(), which is inside {def_node.name}(): "
                            f"put it on the server function that {n.name}() calls",
                            dec,
                        )

    def _extract_decorators(
        self, decorators: list[ast.expr]
    ) -> tuple[
        RouteAnnotation | None,
        AuthAnnotation | None,
        RateLimitAnnotation | None,
        ServiceAnnotation | None,
        list[PermissionAnnotation],
        AdminAnnotation | None,
    ]:
        route: RouteAnnotation | None = None
        auth: AuthAnnotation | None = None
        rate: RateLimitAnnotation | None = None
        service: ServiceAnnotation | None = None
        perms: list[PermissionAnnotation] = []
        admin_ann: AdminAnnotation | None = None
        for dec in decorators:
            ann = self._extract_annotation(dec)
            if isinstance(ann, RouteAnnotation):
                route = ann
            elif isinstance(ann, AuthAnnotation):
                self._refuse_second("auth", auth, dec)
                auth = ann
            elif isinstance(ann, RateLimitAnnotation):
                self._refuse_second("rate_limit", rate, dec)
                rate = ann
            elif isinstance(ann, ServiceAnnotation):
                service = ann
            elif isinstance(ann, PermissionAnnotation):
                perms.append(ann)
            elif isinstance(ann, AdminAnnotation):
                admin_ann = ann
        return route, auth, rate, service, perms, admin_ann

    def _extract_annotation(self, expr: ast.expr) -> Any:
        # Bare `@auth` / `@admin` decorator without parens
        if isinstance(expr, ast.Name) and expr.id == "auth":
            return AuthAnnotation(ability=None)
        if isinstance(expr, ast.Name) and expr.id == "admin":
            return AdminAnnotation(hidden=False)
        if isinstance(expr, ast.Name) and expr.id in ("rate_limit", "permission", "middleware"):
            raise self._fail(f"@{expr.id} needs arguments: without them it does nothing", expr)

        if not isinstance(expr, ast.Call):
            return None

        fn_name = None
        if isinstance(expr.func, ast.Name):
            fn_name = expr.func.id
        elif isinstance(expr.func, ast.Attribute) and isinstance(expr.func.value, ast.Name) and expr.func.value.id in ("lyn", "Lyn"):
            fn_name = expr.func.attr

        if fn_name in ("admin", "Admin"):
            hidden = False
            for kw in expr.keywords:
                if kw.arg == "hidden" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, bool):
                    hidden = kw.value.value
            return AdminAnnotation(hidden=hidden)

        if fn_name in ("permission", "Permission"):
            key = ""
            label = ""
            group = ""
            description = ""
            fallback = ""
            enforce = True
            if expr.args and isinstance(expr.args[0], ast.Constant) and isinstance(expr.args[0].value, str):
                key = expr.args[0].value
            if len(expr.args) >= 2 and isinstance(expr.args[1], ast.Constant) and isinstance(expr.args[1].value, str):
                label = expr.args[1].value
            if len(expr.args) >= 3 and isinstance(expr.args[2], ast.Constant) and isinstance(expr.args[2].value, str):
                group = expr.args[2].value
            if len(expr.args) >= 4 and isinstance(expr.args[3], ast.Constant) and isinstance(expr.args[3].value, str):
                description = expr.args[3].value
            if len(expr.args) >= 5 and isinstance(expr.args[4], ast.Constant) and isinstance(expr.args[4].value, str):
                fallback = expr.args[4].value
            if len(expr.args) >= 6 and isinstance(expr.args[5], ast.Constant) and isinstance(expr.args[5].value, bool):
                enforce = expr.args[5].value
            for kw in expr.keywords:
                if not isinstance(kw.value, ast.Constant):
                    continue
                if kw.arg == "key" and isinstance(kw.value.value, str):
                    key = kw.value.value
                elif kw.arg == "label" and isinstance(kw.value.value, str):
                    label = kw.value.value
                elif kw.arg == "group" and isinstance(kw.value.value, str):
                    group = kw.value.value
                elif kw.arg == "description" and isinstance(kw.value.value, str):
                    description = kw.value.value
                elif kw.arg == "fallback" and isinstance(kw.value.value, str):
                    fallback = kw.value.value
                elif kw.arg == "enforce" and isinstance(kw.value.value, bool):
                    enforce = kw.value.value
            if key.strip():
                return PermissionAnnotation(
                    key=key.strip(),
                    label=label,
                    group=group,
                    description=description,
                    fallback=fallback,
                    enforce=enforce,
                )
            return None

        if fn_name == "route":
            if not expr.args:
                return None
            first = expr.args[0]
            if not (isinstance(first, ast.Constant) and isinstance(first.value, str)):
                return None
            methods = ["GET"]
            if len(expr.args) >= 2:
                if not self._is_str_list(expr.args[1]):
                    raise self._fail(f"route({first.value!r}): write its methods out as strings, or it would answer to GET", expr.args[1])
                methods = [m.upper() for m in self._extract_str_list(expr.args[1])]
            for kw in expr.keywords:
                if kw.arg in ("method", "methods"):
                    if not self._is_str_list(kw.value):
                        raise self._fail(f"route({first.value!r}): write its methods out as strings, or it would answer to GET", kw.value)
                    methods = [m.upper() for m in self._extract_str_list(kw.value)]
            return RouteAnnotation(path=first.value, methods=methods)

        if fn_name == "auth":
            given = [*expr.args, *(kw.value for kw in expr.keywords if kw.arg == "ability")]
            if not expr.args and not expr.keywords:
                return AuthAnnotation(ability=None)
            if len(given) == 1 and len(expr.args) + len(expr.keywords) == 1 and isinstance(given[0], ast.Constant):
                ability = given[0].value
                if ability is None or (isinstance(ability, str) and ability.strip()):
                    return AuthAnnotation(ability=ability)
            # Taken for a plain @auth, it would let in everybody who is signed in.
            raise self._fail(f'{self._slice(expr)}: auth() takes one ability, written out as a string: @auth("admin")', expr)

        if fn_name == "rate_limit":
            limits = {"max": 60, "per": 60}
            for name, val in [*zip(("max", "per", ""), expr.args), *((kw.arg, kw.value) for kw in expr.keywords)]:
                name = "per" if name == "decay_seconds" else name
                if name not in limits or not isinstance(val, ast.Constant) or type(val.value) is not int:
                    raise self._fail(
                        f"{self._slice(expr)}: rate_limit() takes max and per, written out as whole numbers: "
                        "@rate_limit(max=30, per=60)",
                        expr,
                    )
                limits[name] = val.value
            return RateLimitAnnotation(max=limits["max"], per=limits["per"])

        if fn_name == "service":
            svc = "default"
            if expr.args and isinstance(expr.args[0], ast.Constant) and isinstance(expr.args[0].value, str):
                svc = expr.args[0].value
            return ServiceAnnotation(name=svc)

        return None

    @classmethod
    def _is_str_list(cls, node: ast.expr) -> bool:
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            return bool(node.elts) and all(cls._is_str_list(e) for e in node.elts)
        return isinstance(node, ast.Constant) and isinstance(node.value, str)

    def _extract_str_list(self, node: ast.expr) -> list[str]:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return [node.value]
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            out: list[str] = []
            for elt in node.elts:
                out.extend(self._extract_str_list(elt))
            return out or ["GET"]
        return ["GET"]

    def _extract_params(self, args: ast.arguments) -> list[ParamDef]:
        out: list[ParamDef] = []
        pos_args = list(args.posonlyargs) + list(args.args)
        num_defaults = len(args.defaults)
        first_default_idx = len(pos_args) - num_defaults

        for idx, arg in enumerate(pos_args):
            ann = self._slice(arg.annotation) if arg.annotation else None
            if idx >= first_default_idx:
                dflt = args.defaults[idx - first_default_idx]
                out.append(ParamDef(name=arg.arg, kind="opt", default_code=self._slice(dflt), annotation=ann))
            else:
                out.append(ParamDef(name=arg.arg, kind="req", annotation=ann))

        if args.vararg:
            out.append(ParamDef(name=args.vararg.arg, kind="rest"))

        for arg, dflt in zip(args.kwonlyargs, args.kw_defaults):
            ann = self._slice(arg.annotation) if arg.annotation else None
            if dflt is not None:
                out.append(ParamDef(name=arg.arg, kind="keyopt", default_code=self._slice(dflt), annotation=ann))
            else:
                out.append(ParamDef(name=arg.arg, kind="keyreq", annotation=ann))

        if args.kwarg:
            out.append(ParamDef(name=args.kwarg.arg, kind="keyrest"))

        return out

    def _analyze_component(
        self,
        def_node: ast.FunctionDef,
        name: str,
        params: list[ParamDef],
        route: RouteAnnotation | None,
        auth: AuthAnnotation | None,
        rate_limit: RateLimitAnnotation | None,
        service: ServiceAnnotation | None,
        permissions: list[PermissionAnnotation] | None = None,
    ) -> ComponentDef:
        state_vars: list[StateVar] = []
        context_vars: list[ContextVar] = []
        live_vars: list[LiveVar] = []
        call_specs: list[CallSpec] = []
        local_handlers: list[LocalHandler] = []
        plain_assignments(def_node.body)
        store_counts: dict[str, int] = {}
        for stored, _ in stored_names(def_node.body):
            store_counts[stored] = store_counts.get(stored, 0) + 1
        bases: dict[int, list[tuple[str, Base]]] = {}  # id(statement) -> the names it declares

        for stmt in def_node.body:
            # 1. `data, status, error, loading, run, progress, error_data, code = call(...)`
            if (
                isinstance(stmt, ast.Assign)
                and len(stmt.targets) == 1
                and isinstance(stmt.targets[0], (ast.Tuple, ast.List))
                and self._is_bare_call(stmt.value, "call")
            ):
                spec = self._extract_call_spec(stmt)
                call_specs.append(spec)
                bases[id(stmt)] = [(v, Base("runner" if slot == "run" else "state")) for slot, v in spec.vars.items()]
                continue

            # 2. Nested `def handler(...): ...`
            if isinstance(stmt, ast.FunctionDef):
                local_handlers.append(LocalHandler(name=stmt.name, node=stmt, line=stmt.lineno))
                bases[id(stmt)] = [(stmt.name, Base("handler", stmt))]
                continue

            # 3. Single assignment: `x = state(...)`, `x = context(...)`, `x = live(...)`, `h = lambda ...`, `d = expr`
            if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
                vname = stmt.targets[0].id
                val = stmt.value
                if isinstance(val, ast.Call) and isinstance(val.func, ast.Name):
                    fname = val.func.id
                    if fname == "state":
                        init_node = val.args[0] if val.args else None
                        init_code = self._slice(init_node) if init_node is not None else "None"
                        state_vars.append(StateVar(name=vname, init_node=init_node, init_code=init_code, line=stmt.lineno))
                        bases[id(stmt)] = [(vname, Base("state"))]
                        continue
                    if fname == "context":
                        if not val.args:
                            raise CompileError("context() requires a key name", file=self._file, line=stmt.lineno, col=stmt.col_offset + 1)
                        key_node = val.args[0]
                        default_node = val.args[1] if len(val.args) >= 2 else None
                        context_vars.append(
                            ContextVar(
                                name=vname,
                                key_code=self._slice(key_node),
                                default_code=self._slice(default_node) if default_node is not None else "None",
                                key_node=key_node,
                                default_node=default_node,
                                line=stmt.lineno,
                            )
                        )
                        bases[id(stmt)] = [(vname, Base("state"))]
                        continue
                    if fname == "live":
                        if not val.args:
                            raise CompileError("live() requires at least 1 argument", file=self._file, line=stmt.lineno, col=stmt.col_offset + 1)
                        if val.keywords:
                            raise self._fail('live() takes no keyword arguments: live("channel", list_rows()) or live(list_rows())', stmt)
                        if len(val.args) >= 2:
                            live_vars.append(
                                LiveVar(
                                    name=vname,
                                    channel_code=self._slice(val.args[0]),
                                    init_code=self._slice(val.args[1]),
                                    auto_expr_node=None,
                                    line=stmt.lineno,
                                )
                            )
                        else:
                            live_vars.append(
                                LiveVar(
                                    name=vname,
                                    channel_code=None,
                                    init_code=self._slice(val.args[0]),
                                    auto_expr_node=val.args[0],
                                    line=stmt.lineno,
                                )
                            )
                        bases[id(stmt)] = [(vname, Base("state"))]
                        continue

                if isinstance(val, ast.Lambda) and store_counts.get(vname) == 1:
                    local_handlers.append(LocalHandler(name=vname, node=val, line=stmt.lineno))
                    bases[id(stmt)] = [(vname, Base("handler", val))]

        self._refuse_nested_state(def_node, bases, store_counts, params)
        uses_page_path = self._contains_page_path(def_node)
        has_events = self._component_has_events(def_node)
        uses_nav = uses_page_path or self._contains_navigate(def_node)
        is_interactive = bool(state_vars or context_vars or live_vars or call_specs or has_events or uses_page_path)

        flow: Flow | None = None
        derived_vars: list[DerivedVar] = []
        static_locals: list[DerivedVar] = []
        page_bindings: list[PageBinding] = []
        if is_interactive:
            reader = Reader(self._jsx_nodes)
            branches_as_ifs(def_node.body, reader, [0])
            self._meta_as_head(def_node)
            flow = Flow(def_node, [p.name for p in params], bases, reader, self._file, self._helpers)
            page_bindings = [PageBinding(kind=p.kind, tree=p.tree, line=p.line) for p in flow.pages]
            for lname, val in flow.final.items():
                if isinstance(val, Leaf) and lname[0] != "$" and isinstance(val.expr, ast.expr):
                    local = DerivedVar(name=lname, expr_node=val.expr, expr_code=self._slice(val.expr), line=val.expr.lineno)
                    if flow.value_reactive(val):
                        derived_vars.append(local)
                    elif lname not in {p.name for p in params}:
                        static_locals.append(local)

        return ComponentDef(
            name=name,
            params=params,
            ast_node=def_node,
            line=def_node.lineno,
            col=def_node.col_offset + 1,
            state_vars=state_vars,
            context_vars=context_vars,
            live_vars=live_vars,
            call_specs=call_specs,
            derived_vars=derived_vars,
            static_locals=static_locals,
            local_handlers=local_handlers,
            page_bindings=page_bindings,
            uses_page_path=uses_page_path,
            is_interactive=is_interactive,
            uses_blocks=False,
            uses_server=False,
            uses_nav=uses_nav,
            route=route,
            auth=auth,
            rate_limit=rate_limit,
            service=service,
            permissions=list(permissions or []),
            flow=flow,
        )

    def _refuse_nested_state(
        self,
        def_node: ast.FunctionDef,
        bases: dict[int, list[tuple[str, Base]]],
        stored: dict[str, int],
        params: list[ParamDef],
    ) -> None:
        """state(), context(), live() and call() anywhere but in a statement of their own at the top level."""
        forms = {
            "state": "name = state(...)",
            "context": 'name = context("key", ...)',
            "live": "name = live(...)",
            "call": "data, status, error, loading, run = call(...)",
        }
        taken = self._module_names | set(stored) | {p.name for p in params}
        for stmt in def_node.body:
            if id(stmt) in bases or isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            for n in in_scope(stmt):
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in forms and n.func.id not in taken:
                    raise self._fail(
                        f"{n.func.id}() works only as `{forms[n.func.id]}`, a statement of its own at the top level of a "
                        "component, not in an if, a loop or an expression: the browser must have it whatever the server "
                        "rendered",
                        n,
                    )

    def _is_bare_call(self, node: ast.AST, name: str) -> bool:
        return isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == name

    def _meta_as_head(self, def_node: ast.FunctionDef) -> None:
        """Page.meta(name, content) as Page.head(<meta name={name} content={content} />), which follows state."""
        for node in ast.walk(def_node):
            if not (isinstance(node, ast.Call) and self._is_page_call(node) and node.func.attr == "meta"):  # type: ignore[attr-defined]
                continue
            given = {**dict(zip(("name", "content", "property_attr"), node.args)), **{k.arg: k.value for k in node.keywords}}
            as_property = given.pop("property_attr", ast.Constant(False))
            if set(given) != {"name", "content"} or not isinstance(as_property, ast.Constant):
                continue
            names = {"name": "property" if as_property.value else "name", "content": "content"}
            attrs = [
                AttrNode(name=names[k], kind="expr", value=ast.unparse(v), line=node.lineno, col=node.col_offset + 1)
                for k, v in sorted(given.items(), reverse=True)
            ]
            self._jsx_nodes.append(ElementNode(tag="meta", attrs=attrs, line=node.lineno, col=node.col_offset + 1))
            markup = ast.Call(ast.Name("__lyn_jsx__", ast.Load()), [ast.Constant(len(self._jsx_nodes) - 1)], [])
            node.func.attr, node.args, node.keywords = "head", [markup], []  # type: ignore[attr-defined]
            ast.copy_location(markup, node)
            ast.fix_missing_locations(node)

    def _is_page_call(self, node: ast.AST) -> bool:
        return (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "Page"
        )

    def _extract_call_spec(self, assign: ast.Assign) -> CallSpec:
        slots = CALL_SLOTS
        target = assign.targets[0]
        assert isinstance(target, (ast.Tuple, ast.List))
        vars_map: dict[str, str] = {}
        for idx, elt in enumerate(target.elts):
            if idx >= len(slots):
                break
            if isinstance(elt, ast.Name) and not elt.id.startswith("_"):
                vars_map[slots[idx]] = elt.id

        call_node = assign.value
        assert isinstance(call_node, ast.Call)
        if not call_node.args:
            raise CompileError(
                "call() requires a URL or callback target",
                file=self._file,
                line=assign.lineno,
                col=assign.col_offset + 1,
            )
        target_node = call_node.args[0]
        options: dict[str, dict[str, Any]] = {}
        for kw in call_node.keywords:
            if kw.arg:
                options[kw.arg] = {"node": kw.value, "code": self._slice(kw.value)}

        is_cb = isinstance(target_node, ast.Lambda)
        return CallSpec(
            vars=vars_map,
            target_node=target_node,
            target_code=self._slice(target_node),
            options=options,
            is_callback=is_cb,
            line=assign.lineno,
        )

    def _contains_page_path(self, root: ast.AST) -> bool:
        for n in ast.walk(root):
            if self._is_page_call(n) and n.func.attr == "path":  # type: ignore[union-attr]
                return True
            if (
                isinstance(n, ast.Attribute)
                and isinstance(n.value, ast.Name)
                and n.value.id == "Page"
                and n.attr == "path"
            ):
                return True
        return False

    def _check_markup_syntax(self) -> None:
        """Python's syntax error in a {...} of the markup, at its line: the compiled file has the expression as it
        is written, so it wouldn't load (and the browser's copy of a handler couldn't be compiled)."""

        def check(code: str, line: int, col: int) -> None:
            try:
                ast.parse("(" + code + "\n)", mode="eval")
            except SyntaxError as exc:
                raise CompileError(
                    exc.msg or "Python syntax error",
                    file=self._file,
                    line=line + max(0, min(exc.lineno or 1, code.count("\n") + 1) - 1),  # (not the ")" added here)
                    col=col,
                ) from exc

        def walk(node: Any) -> None:
            if isinstance(node, ExprNode):
                check(node.code, node.line, node.col)
            if isinstance(node, (ElementNode, ComponentNode)):
                for attr in node.attrs:
                    if attr.kind == "expr":
                        check(str(attr.value), attr.line, attr.col)
            for child in getattr(node, "children", ()):
                walk(child)

        for node in self._jsx_nodes:
            walk(node)

    def _contains_navigate(self, root: ast.AST) -> bool:
        for n in ast.walk(root):
            if self._is_bare_call(n, "navigate"):
                return True
        # Also inspect JSX expressions inside this node
        for jid in self._collect_jsx_ids(root):
            if self._jsx_contains_call(self._jsx_nodes[jid], "navigate"):
                return True
        return False

    def _jsx_contains_call(self, jnode: Any, fn_name: str) -> bool:
        if isinstance(jnode, (ElementNode, ComponentNode)):
            for attr in jnode.attrs:
                if attr.kind == "expr" and fn_name in attr.value:
                    try:
                        tree = ast.parse(attr.value, mode="eval")
                        if any(self._is_bare_call(n, fn_name) for n in ast.walk(tree)):
                            return True
                    except SyntaxError:
                        pass
            return any(self._jsx_contains_call(c, fn_name) for c in jnode.children)
        if isinstance(jnode, FragmentNode):
            return any(self._jsx_contains_call(c, fn_name) for c in jnode.children)
        if isinstance(jnode, ExprNode):
            try:
                tree = ast.parse(jnode.code, mode="eval")
                if any(self._is_bare_call(n, fn_name) for n in ast.walk(tree)):
                    return True
                for jid in self._collect_jsx_ids(tree):
                    if self._jsx_contains_call(self._jsx_nodes[jid], fn_name):
                        return True
            except SyntaxError:
                pass
        return False

    def _component_has_events(self, def_node: ast.FunctionDef) -> bool:
        return any(self._jsx_has_events(self._jsx_nodes[jid]) for jid in self._collect_jsx_ids(def_node))

    def _jsx_has_events(self, jnode: Any) -> bool:
        if isinstance(jnode, (ElementNode, ComponentNode)):
            if any(EVENT_ATTR_RE.match(a.name) for a in jnode.attrs):
                return True
            return any(self._jsx_has_events(c) for c in jnode.children)
        if isinstance(jnode, FragmentNode):
            return any(self._jsx_has_events(c) for c in jnode.children)
        if isinstance(jnode, ExprNode):
            try:
                tree = ast.parse(jnode.code, mode="eval")
            except SyntaxError:
                return False
            return any(self._jsx_has_events(self._jsx_nodes[jid]) for jid in self._collect_jsx_ids(tree))
        return False

    def _collect_jsx_ids(self, node: ast.AST) -> list[int]:
        ids: list[int] = []
        for n in ast.walk(node):
            if (
                isinstance(n, ast.Call)
                and isinstance(n.func, ast.Name)
                and n.func.id == "__lyn_jsx__"
                and n.args
                and isinstance(n.args[0], ast.Constant)
                and isinstance(n.args[0].value, int)
            ):
                ids.append(n.args[0].value)
        return ids

    def _pure_browser_function(self, def_node: ast.FunctionDef, fn_by_name: dict[str, FunctionDef]) -> bool:
        param_names = {p.name for p in self._extract_params(def_node.args)}
        local_assigned: set[str] = set(param_names)
        for n in ast.walk(def_node):
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
                local_assigned.add(n.id)
            elif isinstance(n, ast.ExceptHandler) and n.name:
                local_assigned.add(n.name)
            elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n is not def_node:
                local_assigned.add(n.name)
            elif isinstance(n, ast.arg):
                local_assigned.add(n.arg)

        for n in ast.walk(def_node):
            if isinstance(n, (ast.Import, ast.ImportFrom, ast.Global, ast.Await, ast.Yield, ast.YieldFrom)):
                return False
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load):
                ident = n.id
                if ident in SERVER_ONLY_NAMES:
                    return False
                if ident in local_assigned or ident in BROWSER_SAFE_BUILTINS or ident in fn_by_name:
                    continue
                if ident and ident[0].isupper():
                    return False
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name):
                fname = n.func.id
                if fname not in BROWSER_SAFE_BUILTINS and fname not in fn_by_name and fname not in local_assigned:
                    return False
        return True

    def _mark_handler_server_calls(self, comp: ComponentDef, fn_by_name: dict[str, FunctionDef]) -> None:
        # 1. Local handlers
        for lh in comp.local_handlers:
            self._scan_calls_for_server(lh.node, fn_by_name, comp)

        # 1b. Handlers chosen in an if (`save = lambda: ...` in its branches)
        if comp.flow is not None:
            for lam in comp.flow.lambdas:
                self._scan_calls_for_server(lam, fn_by_name, comp)

        # 2. call() callback targets
        for cs in comp.call_specs:
            if cs.is_callback:
                self._scan_calls_for_server(cs.target_node, fn_by_name, comp)

        # 3. live() initializers (so live.js can refresh via /_lyn/rpc on push events)
        for lv in comp.live_vars:
            try:
                tree = ast.parse(lv.init_code, mode="eval")
                self._scan_calls_for_server(tree, fn_by_name, comp)
            except SyntaxError:
                pass

        # 4. Event attributes in JSX
        for jid in self._collect_jsx_ids(comp.ast_node):
            self._walk_jsx_for_server_calls(self._jsx_nodes[jid], fn_by_name, comp)

    def _walk_jsx_for_server_calls(self, jnode: Any, fn_by_name: dict[str, FunctionDef], comp: ComponentDef) -> None:
        if isinstance(jnode, (ElementNode, ComponentNode)):
            for attr in jnode.attrs:
                if EVENT_ATTR_RE.match(attr.name) and attr.kind == "expr":
                    try:
                        tree = ast.parse(attr.value, mode="eval")
                        self._scan_calls_for_server(tree, fn_by_name, comp)
                        # onClick={save}: the file's function is what the click calls
                        if isinstance(tree.body, ast.Name) and tree.body.id in fn_by_name:
                            fn_by_name[tree.body.id].called_from_handlers = True
                            comp.uses_server = True
                    except SyntaxError:
                        pass
            for child in jnode.children:
                self._walk_jsx_for_server_calls(child, fn_by_name, comp)
        elif isinstance(jnode, FragmentNode):
            for child in jnode.children:
                self._walk_jsx_for_server_calls(child, fn_by_name, comp)
        elif isinstance(jnode, ExprNode):
            try:
                tree = ast.parse(jnode.code, mode="eval")
                for jid in self._collect_jsx_ids(tree):
                    self._walk_jsx_for_server_calls(self._jsx_nodes[jid], fn_by_name, comp)
            except SyntaxError:
                pass

    def _scan_calls_for_server(self, node: ast.AST, fn_by_name: dict[str, FunctionDef], comp: ComponentDef) -> None:
        for n in ast.walk(node):
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name):
                fname = n.func.id
                if fname in fn_by_name:
                    fn_by_name[fname].called_from_handlers = True
                    comp.uses_server = True
