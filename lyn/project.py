"""Project discovery, compilation, caching, routing, and SSR rendering for .lynpy apps."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import linecache
import os
import re
import shutil
import sys
import threading
import types
from dataclasses import dataclass
from typing import Any

from .compiler.analyzer import AuthAnnotation, ComponentDef, FunctionDef, RateLimitAnnotation
from .compiler.file_compiler import CompiledFile, FileCompiler
from .config import Config
from .errors import CompileError, LynError
from .runtime.browser_runtime import BrowserRuntime
from .runtime.component_context import ComponentContext
from .runtime.context_store import ContextStore
from .runtime.page import Page
from .runtime.raw_html import RawHtml
from .runtime.server_registry import ServerRegistry
from .runtime.z_index import ZIndex

_HMR_SKIP_DIRS = frozenset({".lyn-cache", "__pycache__", "data", ".git", "node_modules", ".venv", "venv"})


@dataclass
class PageRoute:
    pattern: str
    regex: re.Pattern[str]
    param_names: list[str]
    file: str
    mod: types.ModuleType
    comp_def: ComponentDef
    layouts: list[tuple[types.ModuleType, str]]


@dataclass
class EndpointRoute:
    pattern: str
    regex: re.Pattern[str]
    param_names: list[str]
    methods: list[str]
    file: str
    mod: types.ModuleType
    fn_def: FunctionDef


class Project:
    @classmethod
    def from_config(cls, path: str | None = None) -> Project:
        return cls(Config.load_file(path or os.getcwd()))

    def __init__(self, config: Config | str | None = None) -> None:
        if isinstance(config, Config):
            self.config = config
        elif isinstance(config, str):
            self.config = Config.load_file(config)
        else:
            self.config = Config()

        self.compiled_files: dict[str, CompiledFile] = {}
        self._modules: dict[str, types.ModuleType] = {}
        self._mtimes: dict[str, tuple[int, int]] = {}
        self.components: dict[str, dict[str, Any]] = {}
        self.page_routes: list[PageRoute] = []
        self.endpoint_routes: list[EndpointRoute] = []
        self.not_found_route: PageRoute | None = None
        self.server_registry = ServerRegistry()
        self.server_registry.guard = self.config.rpc_guard
        self.server_registry.auth_resolver = self.config.auth_resolver
        self.server_registry.config = self.config
        self._bootstrap_loaded = False
        self._lock = threading.RLock()
        self.refresh()

    def boot(self) -> None:
        self._load_bootstrap()

    def rel_path(self, file_path: str) -> str:
        root = self.config.root.rstrip(os.sep) + os.sep
        return file_path[len(root) :] if file_path.startswith(root) else file_path

    def all_functions(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for file_path, cf in self.compiled_files.items():
            mod = self._modules.get(file_path)
            if mod is None:
                continue
            for fn in cf.functions:
                out.append({"file": file_path, "mod": mod, "fn_def": fn})
        return out

    def version_token(self) -> str:
        raw = "|".join(f"{k}:{v}" for k, v in sorted(self._mtimes.items()))
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]

    def hmr_fingerprint(self) -> dict[str, str]:
        """Stat-only fingerprint of project code & CSS for dev HMR (`/_lyn/hmr`).

        Never compiles `.lynpy` files, so editing a file with a syntax/compile error still
        returns a fresh `code` hash — letting `hmr.js` fetch the error overlay and recover
        as soon as the fix is saved.
        """
        root = self.config.root
        cache_path = self.config.cache_path
        code_entries: list[str] = []
        seen_code: set[str] = set()

        def stat_into(path: str, bucket: list[str], seen: set[str]) -> None:
            abs_p = os.path.abspath(path)
            if abs_p in seen:
                return
            seen.add(abs_p)
            try:
                st = os.stat(abs_p)
            except OSError:
                return
            rel = self.rel_path(abs_p).replace(os.sep, "/")
            bucket.append(f"{rel}:{st.st_mtime_ns}:{st.st_size}")

        def scan_dir(base_dir: str, exts: tuple[str, ...], bucket: list[str], seen: set[str]) -> None:
            if not os.path.isdir(base_dir):
                return
            for dirpath, dirnames, filenames in os.walk(base_dir):
                dirnames[:] = [
                    d
                    for d in sorted(dirnames)
                    if d not in _HMR_SKIP_DIRS and os.path.abspath(os.path.join(dirpath, d)) != cache_path
                ]
                for fn in sorted(filenames):
                    low = fn.lower()
                    if any(low.endswith(ext) for ext in exts):
                        stat_into(os.path.join(dirpath, fn), bucket, seen)

        for name in ("lyn.json", "bootstrap.py"):
            candidate = os.path.join(root, name)
            if os.path.isfile(candidate):
                stat_into(candidate, code_entries, seen_code)
        if self.config.bootstrap_path and os.path.isfile(self.config.bootstrap_path):
            stat_into(self.config.bootstrap_path, code_entries, seen_code)
        if os.path.isdir(root):
            try:
                for fn in sorted(os.listdir(root)):
                    if fn.lower().endswith((".lynpy", ".py")):
                        full = os.path.join(root, fn)
                        if os.path.isfile(full):
                            stat_into(full, code_entries, seen_code)
            except OSError:
                pass

        code_dirs: list[str] = list(self.config.source_paths)
        if self.config.pages_path:
            code_dirs.append(self.config.pages_path)
        for extra in ("ui", "app"):
            code_dirs.append(os.path.abspath(os.path.join(root, extra)))

        scanned_dirs: set[str] = set()
        for d in code_dirs:
            abs_d = os.path.abspath(d)
            if abs_d in scanned_dirs or abs_d == cache_path:
                continue
            scanned_dirs.add(abs_d)
            scan_dir(abs_d, (".lynpy", ".py"), code_entries, seen_code)

        css_entries: list[str] = []
        seen_css: set[str] = set()
        scan_dir(self.config.public_path, (".css",), css_entries, seen_css)

        code_entries.sort()
        css_entries.sort()
        code_hash = hashlib.sha1("\n".join(code_entries).encode("utf-8")).hexdigest()[:16]
        css_hash = hashlib.sha1("\n".join(css_entries).encode("utf-8")).hexdigest()[:16]
        return {"code": code_hash, "css": css_hash, "version": code_hash}

    @staticmethod
    def _file_stamp(path: str) -> tuple[int, int]:
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size)

    def refresh(self, force: bool = False) -> bool:
        with self._lock:
            self._load_bootstrap()
            files = self._discover_files()
            stamps: dict[str, tuple[int, int]] = {f: self._file_stamp(f) for f in files}
            changed = (
                force
                or sorted(files) != sorted(self._mtimes.keys())
                or any(stamps[f] != self._mtimes.get(f) for f in files)
            )
            if not changed:
                return False

            # Stage compilations before committing so a CompileError never poisons self._mtimes
            # or leaves partial modules/tables behind.
            new_compiled = dict(self.compiled_files)
            new_modules = dict(self._modules)
            for f in files:
                if force or self._mtimes.get(f) != stamps[f] or f not in new_compiled:
                    linecache.checkcache(f)
                    cf = FileCompiler.compile_file(f)
                    new_compiled[f] = cf
                    new_modules[f] = self._load_compiled_module(cf)

            for removed in list(new_compiled.keys()):
                if removed not in stamps:
                    new_compiled.pop(removed, None)
                    new_modules.pop(removed, None)

            for f, cf in new_compiled.items():
                for guarded in [*cf.components, *cf.functions]:
                    self._adopt_guards(getattr(new_modules[f], guarded.name, None), guarded)
                for exc in self._misplaced_guards(cf):
                    raise exc

            self.compiled_files = new_compiled
            self._modules = new_modules
            self._mtimes = stamps
            self._rebuild_tables()
            return True

    def check(self) -> list[CompileError]:
        errors: list[CompileError] = []
        for f in self._discover_files():
            try:
                errors.extend(self._misplaced_guards(FileCompiler.compile_file(f)))
            except CompileError as exc:
                errors.append(exc)
        return errors

    def write_cache(self) -> int:
        compiled_dir = os.path.join(self.config.cache_path, "compiled")
        os.makedirs(compiled_dir, exist_ok=True)
        for cf in self.compiled_files.values():
            base = os.path.basename(cf.file)
            if base.endswith(".lynpy"):
                base = base[:-6]
            stem = f"{base}.{cf.fingerprint}"
            with open(os.path.join(compiled_dir, f"{stem}.py"), "w", encoding="utf-8") as fh:
                fh.write(cf.python_code)
            if cf.js_code.strip():
                with open(os.path.join(compiled_dir, f"{stem}.js"), "w", encoding="utf-8") as fh:
                    fh.write(cf.js_code)
        return len(self.compiled_files)

    def clear_cache(self) -> None:
        if os.path.isdir(self.config.cache_path):
            shutil.rmtree(self.config.cache_path)

    def render_component(self, name: str, props: dict[str, Any] | None = None) -> RawHtml:
        if self.config.hmr_enabled():
            self.refresh()
        resolved = self.resolve_component(name)
        if resolved is None:
            raise LynError(f"Unknown Lyn component '{name}'")
        mod, comp_name = resolved
        fn = getattr(mod, comp_name)
        return RawHtml.wrap(ComponentContext._invoke(fn, dict(props or {})))

    def render_fragment(
        self,
        name: str,
        props: dict[str, Any] | None = None,
        *,
        include_scripts: bool = False,
    ) -> tuple[str, dict[str, Any]]:
        """Renders a named component fragment (for emails, Flask/Django/FastAPI embedding)."""
        Page.reset(path="/")
        ZIndex.reset()
        ContextStore.reset()
        ComponentContext.reset(resolver=self.resolve_component)
        html = str(self.render_component(name, props or {}))
        islands = ComponentContext.islands()
        scripts = ""
        if include_scripts:
            scripts = BrowserRuntime.scripts_for(
                compiled_files=list(self.compiled_files.values()),
                islands=islands,
                assets_path=self.config.assets_path,
                spa=False,
                hot=self.config.hmr_enabled(),
            )
        return (html + scripts, {"islands": islands, "scripts": scripts})

    def render_page_route(
        self,
        route: PageRoute,
        *,
        params: dict[str, str] | None = None,
        request_path: str = "/",
        csrf_token: str | None = None,
    ) -> dict[str, Any]:
        Page.reset(path=request_path)
        ZIndex.reset()
        ContextStore.reset()
        ComponentContext.reset(resolver=self.resolve_component)

        kwargs = self._build_route_kwargs(route.comp_def, params or {})
        fn = getattr(route.mod, route.comp_def.name)
        content = fn(**kwargs)

        # Wrap inside nested Layout.lynpy components (innermost -> outermost)
        for layout_mod, layout_name in reversed(route.layouts):
            layout_fn = getattr(layout_mod, layout_name)
            content = layout_fn(children=content)

        page_snap = Page.snapshot()
        if page_snap["redirect"]:
            return {
                "redirect": page_snap["redirect"],
                "status": page_snap["status"],
                "allow_external": bool(page_snap.get("allow_external")),
            }

        islands = ComponentContext.islands()
        scripts = BrowserRuntime.scripts_for(
            compiled_files=list(self.compiled_files.values()),
            islands=islands,
            assets_path=self.config.assets_path,
            spa=(self.config.navigation == "spa"),
            hot=self.config.hmr_enabled(),
        )
        html = self._wrap_document(str(content), page_snap, scripts, csrf_token=csrf_token)
        return {"html": html, "status": page_snap["status"], "islands": islands}

    def match_page(self, path: str) -> tuple[PageRoute, dict[str, str]] | None:
        clean = self._normalize_path(path)
        for r in self.page_routes:
            m = r.regex.match(clean)
            if m:
                params = {name: m.group(i + 1) for i, name in enumerate(r.param_names)}
                return r, params
        return None

    def match_endpoint(self, method: str, path: str) -> tuple[EndpointRoute, dict[str, str]] | None:
        clean = self._normalize_path(path)
        up = str(method).upper()
        for r in self.endpoint_routes:
            if up not in r.methods and "ANY" not in r.methods:
                continue
            m = r.regex.match(clean)
            if m:
                params = {name: m.group(i + 1) for i, name in enumerate(r.param_names)}
                return r, params
        return None

    def resolve_component(self, name: str) -> tuple[types.ModuleType, str] | None:
        clean = str(name).split(".")[-1]
        entry = self.components.get(str(name)) or self.components.get(clean)
        if entry:
            return entry["mod"], entry["name"]
        return None

    # --- Internal helpers ---

    def _load_bootstrap(self) -> None:
        if self._bootstrap_loaded:
            return
        self._bootstrap_loaded = True
        if self.config.root not in sys.path:
            sys.path.insert(0, self.config.root)
        bp = self.config.bootstrap_path
        if bp and os.path.isfile(bp):
            spec = importlib.util.spec_from_file_location("lyn_project_bootstrap", bp)
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)

    def _discover_files(self) -> list[str]:
        found: list[str] = []
        cache_path = self.config.cache_path
        for src_dir in self.config.source_paths:
            if not os.path.isdir(src_dir):
                continue
            for dirpath, dirnames, filenames in os.walk(src_dir):
                dirnames[:] = [
                    d
                    for d in sorted(dirnames)
                    if d not in _HMR_SKIP_DIRS and os.path.abspath(os.path.join(dirpath, d)) != cache_path
                ]
                for fn in sorted(filenames):
                    if fn.endswith(".lynpy"):
                        found.append(os.path.abspath(os.path.join(dirpath, fn)))
        return list(dict.fromkeys(found))

    def _load_compiled_module(self, cf: CompiledFile) -> types.ModuleType:
        mod = types.ModuleType(cf.module_name)
        mod.__file__ = cf.file
        code_obj = compile(cf.python_code, cf.file, "exec")
        exec(code_obj, mod.__dict__)
        return mod

    def _rebuild_tables(self) -> None:
        self.components = {}
        self.page_routes = []
        self.endpoint_routes = []
        self.not_found_route = None
        self.server_registry = ServerRegistry()
        self.server_registry.guard = self.config.rpc_guard
        self.server_registry.auth_resolver = self.config.auth_resolver
        self.server_registry.config = self.config

        pages_dir = self.config.pages_path
        layouts_by_dir: dict[str, tuple[types.ModuleType, str]] = {}

        # Pass 1: index components, layouts, endpoints, server functions
        for file_path, cf in self.compiled_files.items():
            mod = self._modules[file_path]
            for comp in cf.components:
                self.components[comp.name] = {"mod": mod, "name": comp.name, "file": file_path, "def": comp}
                if pages_dir and file_path.startswith(pages_dir + os.sep) and comp.name == "Layout":
                    layouts_by_dir[os.path.dirname(file_path)] = (mod, comp.name)

            for fn in cf.functions:
                if fn.called_from_handlers:
                    self.server_registry.register(fn.name, mod, fn)
                if fn.route is not None:
                    regex, pnames = self._compile_route_pattern(fn.route.path)
                    self.endpoint_routes.append(
                        EndpointRoute(
                            pattern=fn.route.path,
                            regex=regex,
                            param_names=pnames,
                            methods=fn.route.methods,
                            file=file_path,
                            mod=mod,
                            fn_def=fn,
                        )
                    )

        # Pass 2: build page routes from `pages/` directory and explicit `@route` decorators
        for file_path, cf in self.compiled_files.items():
            mod = self._modules[file_path]
            in_pages = bool(pages_dir and file_path.startswith(pages_dir + os.sep))

            for comp in cf.components:
                if comp.name == "Layout":
                    continue

                if in_pages and comp.name == "NotFound":
                    layouts = self._collect_layouts_for(file_path, pages_dir, layouts_by_dir)  # type: ignore[arg-type]
                    self.not_found_route = PageRoute(
                        pattern="/*",
                        regex=re.compile(r"^.*$"),
                        param_names=[],
                        file=file_path,
                        mod=mod,
                        comp_def=comp,
                        layouts=layouts,
                    )
                    continue

                pattern = None
                if comp.route is not None:
                    pattern = comp.route.path
                elif in_pages and pages_dir:
                    pattern = self._derive_page_pattern(file_path, pages_dir, comp)
                if not pattern:
                    continue

                regex, pnames = self._compile_route_pattern(pattern)
                layouts = self._collect_layouts_for(file_path, pages_dir, layouts_by_dir) if in_pages and pages_dir else []
                self.page_routes.append(
                    PageRoute(
                        pattern=pattern,
                        regex=regex,
                        param_names=pnames,
                        file=file_path,
                        mod=mod,
                        comp_def=comp,
                        layouts=layouts,
                    )
                )

        # Static routes before parameterized routes
        self.page_routes.sort(key=lambda r: (len(r.param_names), -len(r.pattern)))
        self.endpoint_routes.sort(key=lambda r: (len(r.param_names), -len(r.pattern)))

    @staticmethod
    def _adopt_guards(fn: Any, fn_def: Any) -> None:
        """Guards the compiler can't see in the source: `admin_only = auth("admin")`, then `@admin_only`."""
        if fn_def.auth is None and hasattr(fn, "_lyn_auth"):
            fn_def.auth = AuthAnnotation(ability=fn._lyn_auth)
        elif fn_def.auth is not None and callable(fn):
            # For ComponentContext, where a page embeds the component, and for Admin.register()
            fn._lyn_auth = fn_def.auth.ability
        limit = getattr(fn, "_lyn_rate_limit", None)
        if fn_def.rate_limit is None and limit:
            fn_def.rate_limit = RateLimitAnnotation(max=limit["max"], per=limit["per"])
        elif fn_def.rate_limit is not None and callable(fn):
            fn._lyn_rate_limit = {"max": fn_def.rate_limit.max, "per": fn_def.rate_limit.per}

    def _misplaced_guards(self, cf: CompiledFile) -> list[CompileError]:
        """Guards that nothing would ever run: their targets are public, whatever the source says."""
        errors = []
        for comp in cf.components:
            if comp.rate_limit is not None and not self._answers_requests(cf.file, comp):
                errors.append((comp, f"@rate_limit does nothing on <{comp.name}>, which isn't a page or a Layout: put it on the page"))
        for fn in cf.functions:
            guarded = fn.auth or fn.rate_limit or any(p.enforce for p in fn.permissions)
            requested = fn.route or fn.admin or fn.service or fn.called_from_handlers
            if guarded and not requested:
                errors.append((
                    fn,
                    f"the guard on {fn.name}() never runs: it checks calls from outside, and only the app's own code can "
                    "call this function. Put it on the page, component or server function that does",
                ))
        return [CompileError(msg, file=cf.file, line=node.line, col=node.col) for node, msg in errors]

    def _answers_requests(self, file_path: str, comp: ComponentDef) -> bool:
        pages_dir = self.config.pages_path
        if comp.route is not None:
            return True
        in_pages = bool(pages_dir and file_path.startswith(pages_dir + os.sep))
        return in_pages and (comp.name in ("Layout", "NotFound") or self._derive_page_pattern(file_path, str(pages_dir), comp) is not None)

    def layout_guards(self, route: PageRoute) -> list[tuple[types.ModuleType, ComponentDef]]:
        """The layouts around a page, outermost first, with their definitions: a guard on one holds for its pages."""
        out = []
        for mod, name in route.layouts:
            file = next(f for f, m in self._modules.items() if m is mod)
            out.append((mod, next(c for c in self.compiled_files[file].components if c.name == name)))
        return out

    def _collect_layouts_for(
        self, file_path: str, pages_dir: str, layouts_by_dir: dict[str, tuple[types.ModuleType, str]]
    ) -> list[tuple[types.ModuleType, str]]:
        out: list[tuple[types.ModuleType, str]] = []
        cur = os.path.dirname(file_path)
        while True:
            if cur in layouts_by_dir:
                out.insert(0, layouts_by_dir[cur])
            parent = os.path.dirname(cur)
            if cur == pages_dir or parent == cur:
                break
            cur = parent
        return out

    def _derive_page_pattern(self, file_path: str, pages_dir: str, comp: ComponentDef) -> str | None:
        rel = file_path[len(pages_dir + os.sep) :]
        if rel.endswith(".lynpy"):
            rel = rel[:-6]
        segs: list[str] = []
        for s in rel.split(os.sep):
            kebab = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1-\2", s)
            kebab = re.sub(r"([a-z\d])([A-Z])", r"\1-\2", kebab).replace("_", "-").lower()
            segs.append(kebab)

        base = os.path.basename(file_path)
        if base.endswith(".lynpy"):
            base = base[:-6]
        base_camel = "".join(p.capitalize() for p in re.split(r"[_-]", base) if p)
        if comp.name.lower() != base_camel.lower():
            return None

        if segs and segs[-1] == "index":
            segs.pop()

        url = "/" + "/".join(segs)
        for p in comp.params:
            if p.name == "children" or p.kind in ("rest", "keyrest", "opt", "keyopt"):
                continue
            url = f"/:{p.name}" if url == "/" else f"{url}/:{p.name}"
        return url

    def _compile_route_pattern(self, pattern: str) -> tuple[re.Pattern[str], list[str]]:
        clean = self._normalize_path(pattern)
        pnames: list[str] = []
        parts: list[str] = []
        for seg in clean.split("/"):
            m_brace = re.match(r"^\{([A-Za-z_][A-Za-z0-9_]*)\}$", seg)
            m_colon = re.match(r"^:([A-Za-z_][A-Za-z0-9_]*)$", seg)
            if m_brace:
                pnames.append(m_brace.group(1))
                parts.append("([^/]+)")
            elif m_colon:
                pnames.append(m_colon.group(1))
                parts.append("([^/]+)")
            else:
                parts.append(re.escape(seg))
        return re.compile("^" + "/".join(parts) + r"\Z"), pnames

    def _normalize_path(self, path: str) -> str:
        p = str(path)
        if not p.startswith("/"):
            p = "/" + p
        if len(p) > 1 and p.endswith("/"):
            p = p.rstrip("/")
        return p

    def _build_route_kwargs(self, comp_def: ComponentDef, params: dict[str, str]) -> dict[str, Any]:
        kwargs: dict[str, Any] = {}
        for p in comp_def.params:
            if p.name in params:
                val: Any = params[p.name]
                if p.annotation == "int":
                    try:
                        val = int(val)
                    except ValueError:
                        pass
                kwargs[p.name] = val
        return kwargs

    def _wrap_document(
        self,
        body_html: str,
        page_snap: dict[str, Any],
        scripts: str,
        *,
        csrf_token: str | None = None,
    ) -> str:
        low = body_html.lstrip().lower()
        if low.startswith("<!doctype") or low.startswith("<html"):
            return body_html

        from .permissions import Permissions

        title = RawHtml.escape(page_snap.get("title") or "Lyn Python")
        head_tags = "\n".join(page_snap.get("head") or [])
        csrf_meta = f'<meta name="csrf-token" content="{RawHtml.escape(csrf_token)}">' if csrf_token else ""
        rpc_meta = (
            f'<meta name="lyn-rpc" content="{RawHtml.escape(self.config.rpc_path)}">'
            if self.config.rpc_path != "/_lyn/rpc"
            else ""
        )
        nav_meta = '<meta name="lyn-navigation" content="spa">' if self.config.navigation == "spa" else ""
        hmr_meta = '<meta name="lyn-hmr" content="/_lyn/hmr">' if self.config.hmr_enabled() else ""
        perms_meta = ""
        if Permissions.is_active():
            perms_json = json.dumps(Permissions.effective_permissions(), separators=(",", ":"))
            perms_meta = f'<meta name="lyn-permissions" content="{RawHtml.escape(perms_json)}">'

        head_extras = "\n".join(x for x in (nav_meta, hmr_meta, csrf_meta, rpc_meta, perms_meta, head_tags) if x)
        return (
            "<!DOCTYPE html>\n"
            '<html lang="en">\n'
            "<head>\n"
            '<meta charset="utf-8">\n'
            '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
            f"<title>{title}</title>\n"
            f"{head_extras}\n"
            "</head>\n"
            "<body>\n"
            f"{body_html}\n"
            f"{scripts}\n"
            "</body>\n"
            "</html>\n"
        )
