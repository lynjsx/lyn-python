"""Transpiles Python AST nodes (expressions, event handlers, pure helpers, reactive JSX blocks)
into minimal, readable JavaScript that runs on Lyn's modular browser runtime.

Key guarantees:
- Zero `async`/`await` in `.lynpy`: calls to server functions automatically emit
  `await __lyn.callServer(...)` and set `needs_async = True` on the enclosing handler.
- Idiomatic Python built-ins, comprehensions, f-strings, slicing, and methods emit
  `__pe.py.<fn>(...)` and record each helper in `used_py` for per-page tree-shaking.
"""

from __future__ import annotations

import ast
import json
import re
from typing import Any

from .jsx_ast import ComponentNode, ElementNode, ExprNode, FragmentNode, TextNode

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

METHOD_MAP: dict[str, str] = {
    "upper": "upper",
    "lower": "lower",
    "capitalize": "capitalize",
    "title": "title",
    "strip": "strip",
    "lstrip": "lstrip",
    "rstrip": "rstrip",
    "startswith": "startswith",
    "endswith": "endswith",
    "split": "split",
    "splitlines": "splitlines",
    "join": "join",
    "replace": "replace",
    "find": "find",
    "count": "count",
    "isdigit": "isdigit",
    "isalpha": "isalpha",
    "isalnum": "isalnum",
    "isspace": "isspace",
    "zfill": "zfill",
    "removeprefix": "removeprefix",
    "removesuffix": "removesuffix",
    "get": "get",
    "keys": "keys",
    "values": "values",
    "items": "items",
    "update": "update",
    "setdefault": "setdefault",
    "pop": "pop",
    "append": "append",
    "extend": "extend",
    "insert": "insert",
    "remove": "remove",
    "clear": "clear",
    "copy": "copy",
    "index": "index",
}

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
    "z_index": "z_index",
    "z_index_next": "z_index_next",
    "z_index_release": "z_index_release",
    "is_allowed": "is_allowed",
    "isAllowed": "is_allowed",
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


class PyToJs:
    def __init__(
        self,
        jsx_nodes: list[Any] | None = None,
        state_vars: set[str] | None = None,
        derived_vars: dict[str, ast.AST] | None = None,
        prop_vars: set[str] | None = None,
        local_handlers: dict[str, ast.AST] | None = None,
        call_runners: dict[str, int] | None = None,
        server_fns: set[str] | None = None,
        browser_fns: set[str] | None = None,
        component_names: set[str] | None = None,
        locals_set: set[str] | None = None,
        dom_vars: set[str] | None = None,
    ) -> None:
        self._jsx_nodes = jsx_nodes or []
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
        self.used_components: set[str] = set()
        self.needs_async: bool = False

    def _use_py(self, name: str) -> None:
        self.used_py.add(name)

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
            if isinstance(v, (int, float)):
                return repr(v)
            if isinstance(v, str):
                return json.dumps(v)
            return json.dumps(str(v))

        if isinstance(node, ast.JoinedStr):
            return self._emit_fstring(node)

        if isinstance(node, ast.FormattedValue):
            return self._emit_formatted_value(node)

        if isinstance(node, ast.Name):
            return self._emit_var_read(node.id)

        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            items: list[str] = []
            for el in node.elts:
                if isinstance(el, ast.Starred):
                    items.append(f"...{self.emit_expr(el.value)}")
                else:
                    items.append(self.emit_expr(el))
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
            operand = self.emit_expr(node.operand)
            if isinstance(node.op, ast.Not):
                self._use_py("bool")
                return f"(!__pe.py.bool({operand}))"
            if isinstance(node.op, ast.USub):
                return f"(-({operand}))"
            if isinstance(node.op, ast.UAdd):
                return f"(+({operand}))"
            if isinstance(node.op, ast.Invert):
                return f"(~({operand}))"
            return operand

        if isinstance(node, ast.BoolOp):
            return self._emit_bool_op(node)

        if isinstance(node, ast.BinOp):
            return self._emit_bin_op(node)

        if isinstance(node, ast.Compare):
            return self._emit_compare(node)

        if isinstance(node, ast.IfExp):
            self._use_py("bool")
            test = self.emit_expr(node.test)
            body = self.emit_expr(node.body)
            orelse = self.emit_expr(node.orelse)
            return f"(__pe.py.bool({test}) ? ({body}) : ({orelse}))"

        if isinstance(node, ast.Subscript):
            return self._emit_subscript(node)

        if isinstance(node, ast.Attribute):
            return self._emit_attribute(node)

        if isinstance(node, ast.Lambda):
            return self._emit_lambda(node)

        if isinstance(node, ast.Call):
            return self._emit_call(node)

        return "null"

    def emit_statements(self, stmts: list[ast.stmt], return_last: bool = False) -> str:
        if not stmts:
            return ""
        out: list[str] = []
        last_idx = len(stmts) - 1
        for idx, stmt in enumerate(stmts):
            part = self.emit_statement(stmt, as_return=return_last and idx == last_idx)
            if part:
                out.append(part)
        return " ".join(out)

    def emit_statement(self, node: ast.stmt, as_return: bool = False) -> str:
        if isinstance(node, (ast.Pass, ast.Nonlocal, ast.Global)):
            return ""

        if isinstance(node, ast.Return):
            return f"return {self.emit_expr(node.value)};" if node.value is not None else "return null;"

        if isinstance(node, ast.Raise):
            if node.exc is not None:
                if isinstance(node.exc, ast.Call) and node.exc.args:
                    return f"throw new Error({self.emit_expr(node.exc.args[0])});"
                return f"throw new Error({self.emit_expr(node.exc)});"
            return "throw new Error('Error');"

        if isinstance(node, ast.Assign):
            val_js = self.emit_expr(node.value)
            parts: list[str] = []
            for tgt in node.targets:
                parts.append(self._emit_assign_target(tgt, val_js))
            joined = " ".join(parts)
            return joined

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
            return " ".join(parts)

        if isinstance(node, ast.If):
            return self._emit_if_stmt(node, as_return=as_return)

        if isinstance(node, ast.For):
            return self._emit_for_stmt(node)

        if isinstance(node, ast.While):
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

        if isinstance(node, ast.Expr):
            # Support multi-action tuple expression in lambdas/handlers: `((a := 1), (b := 2))`
            if isinstance(node.value, ast.Tuple) and any(
                isinstance(e, (ast.NamedExpr, ast.Call)) for e in node.value.elts
            ):
                seq = [f"{self.emit_expr(e)};" for e in node.value.elts]
                return " ".join(seq)
            expr = self.emit_expr(node.value)
            return f"return {expr};" if as_return else f"{expr};"

        return ""

    def emit_handler_fn(self, node: ast.AST | None, default_param: str = "e") -> dict[str, Any]:
        """Compiles an event handler attribute expression into `{ code: '(s, p, e) => ...', async: bool }`."""
        prev_async = self.needs_async
        self.needs_async = False

        if isinstance(node, ast.Name):
            bname = node.id
            if bname in self._call_runners:
                self.used_modules.add("call")
                self.needs_async = prev_async
                return {"code": f"(s, p, {default_param}) => s.__call({self._call_runners[bname]})", "async": False}
            if bname in self._local_handlers:
                self.needs_async = prev_async
                return self.emit_handler_fn(self._local_handlers[bname], default_param=default_param)

        if isinstance(node, ast.FunctionDef):
            params = [a.arg for a in node.args.args]
            saved_locals = set(self.locals)
            saved_aliases = dict(self._local_aliases)
            saved_dom = set(self._dom_vars)
            js_params: list[str] = []
            for pn in params:
                self.locals.add(pn)
                if pn in ("s", "p"):
                    alias = f"__hp_{pn}"
                    self._local_aliases[pn] = alias
                    js_params.append(alias)
                else:
                    self._local_aliases.pop(pn, None)
                    js_params.append(pn)
            if not js_params:
                js_params.append(default_param)
            self._dom_vars.add(js_params[0])
            body_js = self.emit_statements(node.body, return_last=(default_param == "el"))
            self.locals = saved_locals
            self._local_aliases = saved_aliases
            self._dom_vars = saved_dom
            prefix = "async " if self.needs_async else ""
            code = f"{prefix}(s, p, {', '.join(js_params)}) => {{ {body_js} }}"
        elif isinstance(node, ast.Lambda):
            params = [a.arg for a in node.args.args]
            saved_locals = set(self.locals)
            saved_aliases = dict(self._local_aliases)
            saved_dom = set(self._dom_vars)
            js_params = []
            for pn in params:
                self.locals.add(pn)
                if pn in ("s", "p"):
                    alias = f"__hp_{pn}"
                    self._local_aliases[pn] = alias
                    js_params.append(alias)
                else:
                    self._local_aliases.pop(pn, None)
                    js_params.append(pn)
            if not js_params:
                js_params.append(default_param)
            self._dom_vars.add(js_params[0])
            body_js = self._emit_lambda_handler_body(node.body, as_return=(default_param == "el"))
            self.locals = saved_locals
            self._local_aliases = saved_aliases
            self._dom_vars = saved_dom
            prefix = "async " if self.needs_async else ""
            code = f"{prefix}(s, p, {', '.join(js_params)}) => {{ {body_js} }}"
        else:
            body_js = self._emit_lambda_handler_body(node, as_return=(default_param == "el"))
            prefix = "async " if self.needs_async else ""
            code = f"{prefix}(s, p, {default_param}) => {{ {body_js} }}"

        was_async = self.needs_async
        self.needs_async = prev_async or was_async
        return {"code": code, "async": was_async}

    def _emit_lambda_handler_body(self, body: ast.AST | None, as_return: bool = False) -> str:
        if body is None:
            return ""
        # Handle `lambda: ((a := 1), (b := 2))` sequential statements cleanly
        if isinstance(body, ast.Tuple) and any(isinstance(e, (ast.NamedExpr, ast.Call)) for e in body.elts):
            parts = [f"{self.emit_expr(e)};" for e in body.elts]
            return " ".join(parts)
        expr = self.emit_expr(body)
        return f"return {expr};" if as_return else f"{expr};"

    def emit_jsx_vnode(self, jnode: Any) -> str:
        self.used_modules.add("blocks")

        if isinstance(jnode, TextNode):
            return json.dumps(jnode.text)

        if isinstance(jnode, ExprNode):
            tree = ast.parse(jnode.code, mode="eval")
            return self.emit_expr(tree.body)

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
                        perm_js = self.emit_expr(ast.parse(a.value, mode="eval").body)
                    continue
                key_js = json.dumps(a.name)
                if EVENT_ATTR_RE.match(a.name):
                    if a.kind == "expr":
                        tree = ast.parse(a.value, mode="eval")
                        val_js = self._emit_inline_vnode_handler(
                            tree.body, "el" if a.name == "onMount" else "e"
                        )
                    else:
                        val_js = "null"
                elif a.kind == "string":
                    val_js = json.dumps(a.value)
                elif a.kind == "bool":
                    val_js = "true"
                else:
                    tree = ast.parse(a.value, mode="eval")
                    val_js = self.emit_expr(tree.body)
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
            self.used_modules.add("components")
            self.used_components.add(jnode.name)
            props_pairs: list[str] = []
            key_js = "null"
            perm_js = None
            for a in jnode.attrs:
                if a.name == "key":
                    if a.kind == "string":
                        key_js = json.dumps(a.value)
                    elif a.kind == "expr":
                        key_js = self.emit_expr(ast.parse(a.value, mode="eval").body)
                    continue
                if a.name == "permission":
                    if a.kind == "string":
                        perm_js = json.dumps(a.value)
                    elif a.kind == "expr":
                        perm_js = self.emit_expr(ast.parse(a.value, mode="eval").body)
                    continue
                k = json.dumps(a.name)
                if a.kind == "string":
                    v = json.dumps(a.value)
                elif a.kind == "bool":
                    v = "true"
                else:
                    tree = ast.parse(a.value, mode="eval")
                    if EVENT_ATTR_RE.match(a.name):
                        v = self._emit_inline_vnode_handler(tree.body, "e")
                    else:
                        v = self.emit_expr(tree.body)
                props_pairs.append(f"{k}: {v}")
            children_js = "undefined"
            if jnode.children:
                kids = [self.emit_jsx_vnode(c) for c in jnode.children]
                children_js = f"__pe.frag({', '.join(kids)})"
            comp_ref = f"(__pe.comps && __pe.comps[{json.dumps(jnode.name)}])"
            call_js = f"({comp_ref} ? __pe.c({comp_ref}, {{ {', '.join(props_pairs)} }}, {children_js}, {key_js}) : null)"
            if perm_js is not None:
                self._use_py("is_allowed")
                return f"(__pe.py.is_allowed({perm_js}) ? {call_js} : null)"
            return call_js

        return "null"

    def _emit_inline_vnode_handler(self, node: ast.AST, default_param: str) -> str:
        res = self.emit_handler_fn(node, default_param=default_param)
        return res["code"]

    # --- Internal emitters ---

    def _emit_var_ref(self, name: str) -> str:
        if name in self.locals:
            return name
        if name in self._state_vars:
            return f"s.{name}"
        if name in self._prop_vars:
            self.used_props.add(name)
            return f"p.{name}"
        return name

    def _emit_var_read(self, name: str) -> str:
        if name in self._local_aliases:
            return self._local_aliases[name]
        if name in self.locals:
            return name
        if name in self._state_vars:
            return f"s.{name}"
        if name in self._derived_vars:
            return f"({self.emit_expr(self._derived_vars[name])})"
        if name in self._prop_vars:
            self.used_props.add(name)
            return f"p.{name}"
        if name in self._call_runners:
            self.used_modules.add("call")
            return f"(...__a) => s.__call({self._call_runners[name]}, ...__a)"
        if name in BROWSER_GLOBALS:
            return name
        # A builtin or a file function passed as a value (sorted(xs, key=len), map(str, xs))
        if name in BUILTIN_MAP:
            self._use_py(BUILTIN_MAP[name])
            return f"__pe.py.{BUILTIN_MAP[name]}"
        if name in self._browser_fns:
            self.used_fns.add(name)
            return f"__pe.fn.{name}"
        return name

    def _emit_named_expr(self, node: ast.NamedExpr) -> str:
        name = node.target.id
        val = self.emit_expr(node.value)
        if name in self._state_vars:
            return f"(s.{name} = {val})"
        self.locals.add(name)
        return f"({name} = {val})"

    def _emit_assign_target(self, tgt: ast.AST, val_js: str) -> str:
        if isinstance(tgt, ast.Name):
            name = tgt.id
            if name in self._state_vars:
                return f"s.{name} = {val_js};"
            if name in self.locals:
                return f"{name} = {val_js};"
            self.locals.add(name)
            return f"let {name} = {val_js};"
        if isinstance(tgt, ast.Attribute):
            return f"{self.emit_expr(tgt.value)}.{tgt.attr} = {val_js};"
        if isinstance(tgt, ast.Subscript):
            self._use_py("setitem")
            return f"__pe.py.setitem({self.emit_expr(tgt.value)}, {self.emit_expr(tgt.slice)}, {val_js});"
        if isinstance(tgt, (ast.Tuple, ast.List)):
            names: list[str] = []
            decl = True
            for el in tgt.elts:
                if isinstance(el, ast.Name):
                    if el.id in self._state_vars:
                        names.append(f"s.{el.id}")
                        decl = False
                    else:
                        if el.id in self.locals:
                            decl = False
                        self.locals.add(el.id)
                        names.append(el.id)
            if decl:
                return f"let [{', '.join(names)}] = {val_js};"
            return f"[{', '.join(names)}] = {val_js};"
        return f"{self.emit_expr(tgt)} = {val_js};"

    def _emit_aug_item(self, tgt: ast.Subscript, op: ast.operator, value: ast.expr) -> str:
        """d[k] += v: reads the item and sets it. Python evaluates d, k and v once each, so when d or k is more
        than a name, an attribute or a literal they go in as arguments."""
        self._use_py("setitem")

        def plain(n: ast.expr) -> bool:
            return isinstance(n, (ast.Name, ast.Constant)) or (isinstance(n, ast.Attribute) and plain(n.value))

        if plain(tgt.value) and plain(tgt.slice):
            item = ast.Subscript(value=tgt.value, slice=tgt.slice, ctx=ast.Load())
            obj_js, key_js = self.emit_expr(tgt.value), self.emit_expr(tgt.slice)
            new_js = self._emit_bin_op(ast.BinOp(left=item, op=op, right=value))
            return f"__pe.py.setitem({obj_js}, {key_js}, {new_js});"
        args = ", ".join(self.emit_expr(n) for n in (tgt.value, tgt.slice, value))
        saved_locals = set(self.locals)
        self.locals |= {"__o", "__k", "__v"}
        item = ast.Subscript(value=ast.Name("__o", ast.Load()), slice=ast.Name("__k", ast.Load()), ctx=ast.Load())
        new_js = self._emit_bin_op(ast.BinOp(left=item, op=op, right=ast.Name("__v", ast.Load())))
        self.locals = saved_locals
        return f"((__o, __k, __v) => __pe.py.setitem(__o, __k, {new_js}))({args});"

    def _emit_aug_assign(self, node: ast.AugAssign) -> str:
        if isinstance(node.target, ast.Subscript) and not isinstance(node.target.slice, ast.Slice):
            return self._emit_aug_item(node.target, node.op, node.value)
        val_js = self.emit_expr(node.value)
        if isinstance(node.target, ast.Name):
            ref = self._emit_var_ref(node.target.id)
        else:
            ref = self.emit_expr(node.target)
        if isinstance(node.op, ast.Add):
            self._use_py("add")
            return f"{ref} = __pe.py.add({ref}, {val_js});"
        if isinstance(node.op, ast.Sub):
            return f"{ref} -= ({val_js});"
        if isinstance(node.op, ast.Mult):
            self._use_py("mul")
            return f"{ref} = __pe.py.mul({ref}, {val_js});"
        if isinstance(node.op, ast.Div):
            return f"{ref} /= ({val_js});"
        if isinstance(node.op, ast.FloorDiv):
            self._use_py("floordiv")
            return f"{ref} = __pe.py.floordiv({ref}, {val_js});"
        if isinstance(node.op, ast.Mod):
            self._use_py("mod")
            return f"{ref} = __pe.py.mod({ref}, {val_js});"
        if isinstance(node.op, ast.Pow):
            return f"{ref} = ({ref}) ** ({val_js});"
        if isinstance(node.op, ast.BitOr):
            self._use_py("bitor")
            return f"{ref} = __pe.py.bitor({ref}, {val_js});"
        return f"{ref} = ({ref}) + ({val_js});"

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
        if node.format_spec is not None:
            self._use_py("fmt")
            spec_js = self.emit_expr(node.format_spec)
            return f"__pe.py.fmt({val_js}, {spec_js})"
        self._use_py("fstr")
        return f"__pe.py.fstr({val_js})"

    def _emit_bool_op(self, node: ast.BoolOp) -> str:
        self._use_py("bool")
        vals = [self.emit_expr(v) for v in node.values]
        acc = vals[0]
        for nxt in vals[1:]:
            if isinstance(node.op, ast.And):
                acc = f"((__t) => __pe.py.bool(__t) ? ({nxt}) : __t)({acc})"
            else:
                acc = f"((__t) => __pe.py.bool(__t) ? __t : ({nxt}))({acc})"
        return acc

    def _emit_bin_op(self, node: ast.BinOp) -> str:
        l = self.emit_expr(node.left)
        r = self.emit_expr(node.right)
        if isinstance(node.op, ast.Add):
            self._use_py("add")
            return f"__pe.py.add({l}, {r})"
        if isinstance(node.op, ast.Sub):
            return f"(({l}) - ({r}))"
        if isinstance(node.op, ast.Mult):
            self._use_py("mul")
            return f"__pe.py.mul({l}, {r})"
        if isinstance(node.op, ast.Div):
            return f"(({l}) / ({r}))"
        if isinstance(node.op, ast.FloorDiv):
            self._use_py("floordiv")
            return f"__pe.py.floordiv({l}, {r})"
        if isinstance(node.op, ast.Mod):
            self._use_py("mod")
            return f"__pe.py.mod({l}, {r})"
        if isinstance(node.op, ast.Pow):
            return f"(({l}) ** ({r}))"
        if isinstance(node.op, ast.BitAnd):
            return f"(({l}) & ({r}))"
        if isinstance(node.op, ast.BitOr):
            self._use_py("bitor")  # dict | dict merges
            return f"__pe.py.bitor({l}, {r})"
        if isinstance(node.op, ast.BitXor):
            return f"(({l}) ^ ({r}))"
        if isinstance(node.op, ast.LShift):
            return f"(({l}) << ({r}))"
        if isinstance(node.op, ast.RShift):
            return f"(({l}) >> ({r}))"
        return f"(({l}) + ({r}))"

    def _emit_compare(self, node: ast.Compare) -> str:
        parts: list[str] = []
        left_js = self.emit_expr(node.left)
        for op, comp in zip(node.ops, node.comparators):
            right_js = self.emit_expr(comp)
            if isinstance(op, ast.Eq):
                self._use_py("eq")
                parts.append(f"__pe.py.eq({left_js}, {right_js})")
            elif isinstance(op, ast.NotEq):
                self._use_py("eq")
                parts.append(f"(!__pe.py.eq({left_js}, {right_js}))")
            elif isinstance(op, ast.Lt):
                parts.append(f"(({left_js}) < ({right_js}))")
            elif isinstance(op, ast.LtE):
                parts.append(f"(({left_js}) <= ({right_js}))")
            elif isinstance(op, ast.Gt):
                parts.append(f"(({left_js}) > ({right_js}))")
            elif isinstance(op, ast.GtE):
                parts.append(f"(({left_js}) >= ({right_js}))")
            elif isinstance(op, ast.Is):
                parts.append(f"(({left_js}) === ({right_js}))")
            elif isinstance(op, ast.IsNot):
                parts.append(f"(({left_js}) !== ({right_js}))")
            elif isinstance(op, ast.In):
                self._use_py("contains")
                parts.append(f"__pe.py.contains({right_js}, {left_js})")
            elif isinstance(op, ast.NotIn):
                self._use_py("contains")
                parts.append(f"(!__pe.py.contains({right_js}, {left_js}))")
            left_js = right_js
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
        recv = self.emit_expr(node.value)
        return f"{recv}.{node.attr}"

    def _emit_lambda(self, node: ast.Lambda) -> str:
        params = [a.arg for a in node.args.args]
        saved = set(self.locals)
        saved_aliases = dict(self._local_aliases)
        js_params: list[str] = []
        for pn in params:
            self.locals.add(pn)
            if pn in self._RESERVED_LOOP_NAMES:
                alias = f"__lv_{pn}"
                self._local_aliases[pn] = alias
                js_params.append(alias)
            else:
                self._local_aliases.pop(pn, None)
                js_params.append(pn)
        prev_async = self.needs_async
        self.needs_async = False
        body = self.emit_expr(node.body)
        was_async = self.needs_async
        self.needs_async = prev_async
        self.locals = saved
        self._local_aliases = saved_aliases
        return f"{'async ' if was_async else ''}({', '.join(js_params)}) => ({body})"

    _RESERVED_LOOP_NAMES = frozenset({"s", "p", "e", "__r"})

    def _bind_comprehension_vars(self, generators: list[ast.comprehension]) -> None:
        for gen in generators:
            for n in ast.walk(gen.target):
                if isinstance(n, ast.Name):
                    self.locals.add(n.id)
                    if n.id in self._RESERVED_LOOP_NAMES:
                        self._local_aliases[n.id] = f"__lv_{n.id}"

    def _emit_list_comp(self, node: ast.ListComp | ast.SetComp | ast.GeneratorExp) -> str:
        saved = set(self.locals)
        saved_aliases = dict(self._local_aliases)
        self._use_py("list")
        outer_iters = self._eval_comp_iters_and_bind(node.generators)
        inner = f"__r.push({self.emit_expr(node.elt)});"
        code = self._wrap_comprehensions(node.generators, inner, outer_iters)
        self.locals = saved
        self._local_aliases = saved_aliases
        if isinstance(node, ast.SetComp):
            self._use_py("set")
            return f"__pe.py.set((() => {{ const __r = []; {code} return __r; }})())"
        return f"(() => {{ const __r = []; {code} return __r; }})()"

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
        saved = set(self.locals)
        saved_aliases = dict(self._local_aliases)
        self._use_py("list")
        outer_iters = self._eval_comp_iters_and_bind(node.generators)
        k_js = self.emit_expr(node.key)
        v_js = self.emit_expr(node.value)
        self._use_py("setitem")
        inner = f"__pe.py.setitem(__r, {k_js}, {v_js});"
        code = self._wrap_comprehensions(node.generators, inner, outer_iters)
        self.locals = saved
        self._local_aliases = saved_aliases
        return f"(() => {{ const __r = {{}}; {code} return __r; }})()"

    def _eval_comp_iters_and_bind(self, generators: list[ast.comprehension]) -> list[tuple[str, str, list[str]]]:
        """Evaluate each generator's iterable before binding its target, matching Python scope rules."""
        compiled: list[tuple[str, str, list[str]]] = []
        for gen in generators:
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
        if isinstance(target, ast.Name):
            self.locals.add(target.id)
            if target.id in self._RESERVED_LOOP_NAMES:
                alias = f"__lv_{target.id}"
                self._local_aliases[target.id] = alias
                return alias
            return target.id
        if isinstance(target, (ast.Tuple, ast.List)):
            parts = [self._emit_loop_target(el) for el in target.elts]
            return f"[{', '.join(parts)}]"
        return "__item"

    def _emit_if_stmt(self, node: ast.If, as_return: bool = False) -> str:
        self._use_py("bool")
        test = self.emit_expr(node.test)
        body = self.emit_statements(node.body, return_last=as_return)
        tail = ""
        if node.orelse:
            if len(node.orelse) == 1 and isinstance(node.orelse[0], ast.If):
                tail = f" else {self._emit_if_stmt(node.orelse[0], as_return=as_return)}"
            else:
                tail = f" else {{ {self.emit_statements(node.orelse, return_last=as_return)} }}"
        return f"if (__pe.py.bool({test})) {{ {body} }}{tail}"

    def _emit_for_stmt(self, node: ast.For) -> str:
        self._use_py("list")
        saved = set(self.locals)
        saved_aliases = dict(self._local_aliases)
        tgt = self._emit_loop_target(node.target)
        it = self.emit_expr(node.iter)
        body = self.emit_statements(node.body)
        self.locals = saved
        self._local_aliases = saved_aliases
        return f"for (const {tgt} of __pe.py.list({it})) {{ {body} }}"

    def _emit_try_stmt(self, node: ast.Try, as_return: bool = False) -> str:
        try_body = self.emit_statements(node.body, return_last=as_return)
        catch_part = ""
        if node.handlers:
            h = node.handlers[0]
            err_var = h.name or "__err"
            saved = set(self.locals)
            self.locals.add(err_var)
            h_body = self.emit_statements(h.body, return_last=as_return)
            self.locals = saved
            catch_part = f" catch ({err_var}) {{ {h_body} }}"
        fin_part = ""
        if node.finalbody:
            fin_part = f" finally {{ {self.emit_statements(node.finalbody)} }}"
        return f"try {{ {try_body} }}{catch_part}{fin_part}"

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
        if isinstance(node.func, ast.Name) and node.func.id == "navigate":
            self.used_modules.add("nav")
            url_js = self.emit_expr(node.args[0]) if node.args else '""'
            kw_pairs = [f"{json.dumps(kw.arg)}: {self.emit_expr(kw.value)}" for kw in node.keywords if kw.arg]
            opts_js = f"{{ {', '.join(kw_pairs)} }}"
            return f"__lyn.navigate({url_js}, {opts_js})"

        # 3. Direct function calls (`fn(...)`)
        if isinstance(node.func, ast.Name):
            fname = node.func.id
            js_args = [self.emit_expr(a) for a in node.args]

            if fname in self._call_runners:
                self.used_modules.add("call")
                self.needs_async = True
                all_args = [str(self._call_runners[fname]), *js_args]
                return f"await s.__call({', '.join(all_args)})"

            if fname in self._local_handlers:
                lh = self._local_handlers[fname]
                if isinstance(lh, ast.FunctionDef):
                    params = [a.arg for a in lh.args.args]
                    saved = set(self.locals)
                    for pn in params:
                        self.locals.add(pn)
                    prev_async = self.needs_async
                    self.needs_async = False
                    body = self.emit_statements(lh.body, return_last=True)
                    was_async = self.needs_async
                    self.needs_async = prev_async or was_async
                    self.locals = saved
                    fn_expr = f"{'async ' if was_async else ''}({', '.join(params)}) => {{ {body} }}"
                    call_expr = f"({fn_expr})({', '.join(js_args)})"
                    return f"await {call_expr}" if was_async else call_expr
                if isinstance(lh, ast.Lambda):
                    params = [a.arg for a in lh.args.args]
                    saved = set(self.locals)
                    for pn in params:
                        self.locals.add(pn)
                    prev_async = self.needs_async
                    self.needs_async = False
                    body = self._emit_lambda_handler_body(lh.body, as_return=True)
                    was_async = self.needs_async
                    self.needs_async = prev_async or was_async
                    self.locals = saved
                    fn_expr = f"{'async ' if was_async else ''}({', '.join(params)}) => {{ {body} }}"
                    call_expr = f"({fn_expr})({', '.join(js_args)})"
                    return f"await {call_expr}" if was_async else call_expr

            if fname in self._server_fns:
                self.used_modules.add("server")
                self.needs_async = True
                if node.keywords:
                    kw_obj = "{ " + ", ".join(
                        f"{json.dumps(kw.arg)}: {self.emit_expr(kw.value)}" for kw in node.keywords if kw.arg
                    ) + " }"
                    js_args.append(kw_obj)
                return f"await __lyn.callServer({json.dumps(fname)}, [{', '.join(js_args)}])"

            if fname in self._browser_fns:
                self.used_fns.add(fname)
                return f"__pe.fn.{fname}({', '.join(js_args)})"

            if fname == "sorted":
                self._use_py("sorted")
                it_js = js_args[0] if js_args else "[]"
                key_js = "null"
                rev_js = "false"
                for kw in node.keywords:
                    if kw.arg == "key":
                        key_js = self.emit_expr(kw.value)
                    elif kw.arg == "reverse":
                        rev_js = self.emit_expr(kw.value)
                return f"__pe.py.sorted({it_js}, {key_js}, {rev_js})"

            if fname in BUILTIN_MAP:
                helper = BUILTIN_MAP[fname]
                self._use_py(helper)
                return f"__pe.py.{helper}({', '.join(js_args)})"

            if fname in JS_NEW_CLASSES:
                return f"new {fname}({', '.join(js_args)})"

            if fname in BROWSER_GLOBALS:
                return f"{fname}({', '.join(js_args)})"

            return f"{fname}({', '.join(js_args)})"

        # 4. Method calls (`obj.method(...)`)
        if isinstance(node.func, ast.Attribute):
            m = node.func.attr
            recv_node = node.func.value
            js_args = [self.emit_expr(a) for a in node.args]

            if m in METHOD_MAP and not self._is_dom_receiver(recv_node):
                helper = METHOD_MAP[m]
                self._use_py(helper)
                recv_js = self.emit_expr(recv_node)
                return f"__pe.py.{helper}({', '.join([recv_js, *js_args])})"

            recv_js = self.emit_expr(recv_node)
            return f"{recv_js}.{m}({', '.join(js_args)})"

        # 5. Indirect call expression (`fn_expr(...)`)
        callee = self.emit_expr(node.func)
        js_args = [self.emit_expr(a) for a in node.args]
        return f"({callee})({', '.join(js_args)})"

    def _is_dom_receiver(self, node: ast.AST) -> bool:
        cur = node
        while isinstance(cur, ast.Attribute):
            if cur.attr in ("target", "currentTarget", "dataTransfer", "classList", "style", "dataset", "headers"):
                return True
            cur = cur.value
        if isinstance(cur, ast.Name):
            if cur.id in BROWSER_GLOBALS or cur.id in self._dom_vars:
                return True
        if isinstance(cur, ast.Call) and isinstance(cur.func, ast.Name) and cur.func.id in JS_NEW_CLASSES:
            return True
        return False
