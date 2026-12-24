"""Project discovery, compilation, caching, routing, and SSR rendering for .lynpy apps."""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import json
import linecache
import os
import re
import sys
import threading
import types
from dataclasses import dataclass, replace
from typing import Any, Callable, Iterable

from . import _cache_folder
from ._sources import EXTENSIONS, SKIPPED, discover, extension, stem
from .compiler.analyzer import Analyzer, AuthAnnotation, ComponentDef, FunctionDef, RateLimitAnnotation
from .compiler.browser_components import BrowserComponents
from .compiler.file_compiler import CompiledFile, FileCompiler
from .compiler.py_emitter import compile_module
from .config import Config, ConfigError
from .env import Env
from .errors import CompileError, LynError
from .events import Events
from .runtime.browser_runtime import BrowserRuntime
from .runtime.component_context import ComponentContext
from .runtime.context_store import ContextStore
from .runtime.page import Page
from .runtime.raw_html import RawHtml
from .runtime.server_registry import ServerRegistry
from .runtime.z_index import ZIndex
from .schedule import Schedule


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


def _path_params_fit(param_defs: list[Any], values: dict[str, str]) -> bool:
    """False when a path parameter annotated int, float or bool isn't one (`/users/abc` for `user_id: int`): that
    route doesn't match the URL, which is then another route's or a 404."""
    from .runtime.server_registry import coerce_argument, parse_annotation
    from .errors import RpcError

    for p in param_defs:
        if p.name in values and parse_annotation(p.annotation)[0] in ("int", "float", "bool"):
            try:
                coerce_argument(p, values[p.name])
            except RpcError:
                return False
    return True


def _query_type(param: Any) -> str | None:
    """`int` for a parameter annotated `Query[int]`."""
    m = re.fullmatch(r"(?:lyn\.)?Query(?:\[(.+)\])?", (param.annotation or "").strip().strip("'\""), re.DOTALL)
    return (m.group(1) or "str") if m else None


class _BootstrapApp:
    """`app` in bootstrap.py: the App that serves the project (`lynpy serve`'s, or the one an entry file makes with
    `App.from_config()`). The bootstrap file runs while the project loads, which is before that App exists, so what
    is done to it then (`app.use(...)`, `app.admin(...)`) is kept and done when the App is made."""

    def __init__(self, project: Project) -> None:
        self._project = project

    @property
    def project(self) -> Project:
        return self._project

    def use(self, mw: Any) -> _BootstrapApp:
        self._project._bootstrap_middlewares.append(mw)
        if self._project.app is not None:
            self._project.app._middlewares.append(mw)
        return self

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        app = self._project.app
        if app is not None:
            return getattr(app, name)

        def later(*args: Any, **kwargs: Any) -> _BootstrapApp:
            self._project._bootstrap_calls.append((name, args, kwargs))
            return self

        return later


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
        Env.built(self.config.was_built())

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
        # The App serving this project (App.__init__ attaches it), and what the bootstrap file added to it: its
        # middleware is taken out again when an edited bootstrap file runs anew (see _load_bootstrap).
        self.app: Any = None
        self._bootstrap_stamp: tuple[Any, ...] | None = None
        self._config_stamp: tuple[int, int] | None = None
        self._config_read: Config | None = None  # lyn.json as it was at that stamp
        # For the dev server: the app's Python modules as they were at the last look, and the .lynpy files to load
        # again because one of them changed.
        self._code_stamps: dict[str, tuple[int, int]] | None = None
        self._outdated: set[str] = set()
        self._bootstrap_middlewares: list[Any] = []
        self._bootstrap_calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self._lock = threading.RLock()
        self.refresh()

    def boot(self) -> None:
        self._load_bootstrap(again=self.config.hmr_enabled())

    def attach_app(self, app: Any) -> None:
        """Makes `app` the one bootstrap.py's `app` stands for: middleware the bootstrap file added with
        `app.use()` before the App existed goes in now (first, in its order), and other calls on it are made."""
        with self._lock:
            self.app = app
            for mw in self._bootstrap_middlewares:
                app._middlewares.append(mw)
            calls, self._bootstrap_calls = self._bootstrap_calls, []
            for name, args, kwargs in calls:
                getattr(app, name)(*args, **kwargs)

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

        def scan_dir(base_dir: str, wanted: Callable[[str], Any], bucket: list[str], seen: set[str]) -> None:
            if not os.path.isdir(base_dir):
                return
            for dirpath, dirnames, filenames in os.walk(base_dir):
                dirnames[:] = [
                    d
                    for d in sorted(dirnames)
                    if d not in SKIPPED and os.path.abspath(os.path.join(dirpath, d)) != cache_path
                ]
                for fn in sorted(filenames):
                    if wanted(fn):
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
                    if extension(fn) or fn.lower().endswith(".py"):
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
            scan_dir(abs_d, lambda f: extension(f) or f.lower().endswith(".py"), code_entries, seen_code)

        css_entries: list[str] = []
        seen_css: set[str] = set()
        scan_dir(self.config.public_path, lambda f: f.lower().endswith(".css"), css_entries, seen_css)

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
            again = {f for f in files if f in self._outdated}
            changed = (
                force
                or bool(again)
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
                if force or self._mtimes.get(f) != stamps[f] or f not in new_compiled or f in again:
                    linecache.checkcache(f)
                    cf = FileCompiler.compile_file(f)
                    new_compiled[f] = cf
                    self._take_out([f])
                    new_modules[f] = self._load_compiled_module(cf)

            for removed in list(new_compiled.keys()):
                if removed not in stamps:
                    new_compiled.pop(removed, None)
                    new_modules.pop(removed, None)
                    self._take_out([removed])

            for f, cf in new_compiled.items():
                for guarded in [*cf.components, *cf.functions]:
                    self._adopt_guards(getattr(new_modules[f], guarded.name, None), guarded)
                for exc in self._misplaced_guards(cf):
                    raise exc
            for exc in self._same_names(new_compiled):
                raise exc
            for exc in BrowserComponents(new_compiled.values()).errors():
                raise exc

            self.compiled_files = new_compiled
            self._modules = new_modules
            self._mtimes = stamps
            self._outdated -= again
            self._rebuild_tables()
            return True

    def check(self) -> list[CompileError]:
        errors: list[CompileError] = []
        compiled: dict[str, CompiledFile] = {}
        for f in self._discover_files():
            try:
                compiled[f] = FileCompiler.compile_file(f)
                errors.extend(self._misplaced_guards(compiled[f]))
            except CompileError as exc:
                errors.append(exc)
        errors += self._same_names(compiled)
        # (not with a file missing: its components would be reported as unknown)
        return errors or BrowserComponents(compiled.values()).errors()

    def new_problem(self) -> Callable[[], str | None]:
        """For code that adds a file: a function that says what is wrong now and wasn't when new_problem() was called."""
        known = {str(e) for e in self.check()}
        return lambda: next((str(e) for e in self.check() if str(e) not in known), None)

    def graph(self) -> dict[str, Any]:
        """The component graph Lyn Studio draws: every component with its props, what it renders (and the props it
        passes), the pages and layouts, and the contexts each component reads or writes. A file that doesn't parse
        is listed in `problems` and the rest is still drawn."""
        from .graph import build_graph

        return build_graph(self)

    def write_cache(self) -> int:
        compiled_dir = os.path.join(self.config.cache_path, "compiled")
        os.makedirs(compiled_dir, exist_ok=True)
        written: set[str] = set()
        for cf in self.compiled_files.values():
            name = f"{os.path.basename(cf.file).removesuffix('.' + EXTENSIONS[0])}.{cf.fingerprint}"
            for kind, code in (("py", cf.python_code), ("js", cf.js_code)):
                if code.strip():
                    written.add(f"{name}.{kind}")
                    with open(os.path.join(compiled_dir, f"{name}.{kind}"), "w", encoding="utf-8") as fh:
                        fh.write(code)
        for old in os.listdir(compiled_dir):  # of a file that was edited, renamed or deleted since
            if old not in written and _cache_folder.COMPILED.fullmatch(old):
                os.unlink(os.path.join(compiled_dir, old))
        return len(self.compiled_files)

    def clear_cache(self) -> None:
        """What `lynpy clear` does. Raises ConfigError, and deletes nothing, when the cache folder holds something of the
        app; LynError when something in it can't be deleted."""
        _cache_folder.clear(self.config)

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
        request: Any = None,
    ) -> dict[str, Any]:
        Page.reset(path=request_path)
        ZIndex.reset()
        ContextStore.reset()
        ComponentContext.reset(resolver=self.resolve_component)

        kwargs = self._build_route_kwargs(route.comp_def, params or {}, request)
        fn = getattr(route.mod, route.comp_def.name)
        content = fn(**kwargs)

        # Wrap inside nested Layout.lynpy components (innermost -> outermost). With SPA navigation, each layout's
        # children sit in a <lyn-slot> named after that layout, and the whole body in the slot "" (as PHP's renderer
        # does): nav.js swaps what is inside the deepest layout both pages share, or the whole body when none is.
        spa = self.config.navigation == "spa"
        layout_keys = [self._layout_key(m, n) for m, n in route.layouts]
        for (layout_mod, layout_name), key in zip(reversed(route.layouts), reversed(layout_keys)):
            layout_fn = getattr(layout_mod, layout_name)
            content = layout_fn(children=self._slot(key, content) if spa else content)
        if spa and not str(content).lstrip().lower().startswith(("<!doctype", "<html")):
            content = self._slot("", content)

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
        html = self._wrap_document(str(content), page_snap, scripts, csrf_token=csrf_token, layouts=layout_keys)
        return {"html": html, "status": page_snap["status"], "islands": islands}

    def match_page(self, path: str) -> tuple[PageRoute, dict[str, str]] | None:
        clean = self._normalize_path(path)
        for r in self.page_routes:
            m = r.regex.match(clean)
            if m:
                params = {name: m.group(i + 1) for i, name in enumerate(r.param_names)}
                if _path_params_fit(r.comp_def.params, params):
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
                if _path_params_fit(r.fn_def.params, params):
                    return r, params
        return None

    def resolve_component(self, name: str) -> tuple[types.ModuleType, str] | None:
        clean = str(name).split(".")[-1]
        entry = self.components.get(str(name)) or self.components.get(clean)
        if entry:
            return entry["mod"], entry["name"]
        return None

    # --- Internal helpers ---

    def _load_bootstrap(self, again: bool = True) -> None:
        """Runs the bootstrap file (lyn.json's `bootstrap`) once. With `again` (the dev server, on every request) it
        runs anew when it, one of the app's Python modules or its name in lyn.json changed. Its globals hold `app`
        (the App, see _BootstrapApp) and `project`. What a run put in a list (middleware of `app.use()`, tasks,
        listeners) is taken out before the next run, so an edited file doesn't stack a second copy; registries keyed
        by name (Live channels, Storage disks) are just set again."""
        with self._lock:
            if self._bootstrap_loaded and not again:
                return
            self._reread_config()
            edited = self._drop_edited_modules()
            bp = self.config.bootstrap_path
            if bp and not os.path.isfile(bp):
                self._bootstrap_loaded = False
                raise ConfigError(
                    f"The bootstrap file {bp} doesn't exist (lyn.json's \"bootstrap\"). The app doesn't run without it: its sign-in and access rules may be in there."
                )
            stamp = (bp, *self._file_stamp(bp)) if bp else None
            if self._bootstrap_loaded and stamp == self._bootstrap_stamp and not edited:
                return
            self._bootstrap_loaded = True
            self._bootstrap_stamp = stamp
            if self.config.root not in sys.path:
                sys.path.insert(0, self.config.root)
            # The bootstrap file's folder (app/ in the standard layout) holds the app's Python modules: pages import
            # them by name (`from coop_store import CoopStore`), as they did when they sat next to lyn.json. It comes
            # after Python's own modules: an app/calendar.py must not be what `strptime` finds
            code_dir = os.path.dirname(bp) if bp else None
            if code_dir and code_dir != self.config.root and code_dir not in sys.path:
                installed = (i for i, p in enumerate(sys.path) if os.path.basename(p) in ("site-packages", "dist-packages"))
                sys.path.insert(next(installed, len(sys.path)), code_dir)
            self._drop_bootstrap_middlewares()
            if stamp is None:
                self._default_database()
                return
            spec = importlib.util.spec_from_file_location("lyn_project_bootstrap", bp)
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                mod.app = _BootstrapApp(self)  # type: ignore[attr-defined]
                mod.project = self  # type: ignore[attr-defined]
                self._take_out([bp or ""])
                try:
                    spec.loader.exec_module(mod)
                except BaseException:
                    # Shown on this request; run again on the next one until it is fixed.
                    self._bootstrap_loaded = False
                    raise
            self._default_database()

    def _default_database(self) -> None:
        """lyn.json's "database": the SQLite file used when the bootstrap file connected no database. It is opened
        (and made, with its folder) on the first query."""
        path = self.config.database_path
        if not path:
            return
        from .db import Connection, Db

        if Db.has_connection():
            return

        def open_default() -> Connection:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            return Connection(path=path, wal=True, foreign_keys=True)

        Db.register(open_default, dialect="sqlite")

    def _reread_config(self) -> None:
        """Takes up what changed in lyn.json (the first look only notes how it is)."""
        cfg_file = os.path.join(self.config.root, "lyn.json")
        if not os.path.isfile(cfg_file):
            return
        stamp = self._file_stamp(cfg_file)
        if stamp == self._config_stamp:
            return
        try:
            now = Config.load_file(self.config.root, report=self._config_read is not None)
        except OSError:
            return  # saved at this moment
        except ConfigError:
            if self._config_read is None:
                return  # this Config wasn't read from that file
            raise  # (and again on the next request, until it is right)
        if self._config_read is not None:
            self.config.take_over(self._config_read, now)
        self._config_stamp, self._config_read = stamp, now

    def _own_python_files(self) -> list[str]:
        """The app's Python modules: next to lyn.json, and in ui/, app/ and the bootstrap file's folder."""
        root = self.config.root
        found = {os.path.join(root, f) for f in (os.listdir(root) if os.path.isdir(root) else ()) if f.endswith(".py")}
        folders = [*self.config.source_paths, os.path.join(root, "ui"), os.path.join(root, "app")]
        if self.config.bootstrap_path and os.path.dirname(self.config.bootstrap_path) != root:
            folders.append(os.path.dirname(self.config.bootstrap_path))
        for folder in folders:
            for dirpath, dirnames, filenames in os.walk(folder):
                dirnames[:] = [d for d in dirnames if d not in SKIPPED and d != "site-packages"]
                found.update(os.path.join(dirpath, f) for f in filenames if f.endswith(".py"))
        return sorted(f for f in found if os.path.isfile(f))

    def _drop_edited_modules(self) -> bool:
        """For the dev server: whether a module of the app that is in use was edited. All of the app's modules are then
        forgotten (one may hold what it imported from another), and the .lynpy files that use them load again."""
        if self._code_stamps is not None and not self.config.hmr_enabled():
            return False
        now = {f: self._file_stamp(f) for f in self._own_python_files()}
        before, self._code_stamps = self._code_stamps or {}, now
        changed = {f for f, stamp in before.items() if now.get(f) != stamp}
        if now.keys() - before.keys():
            importlib.invalidate_caches()  # (a new file: Python may remember that there is none)
        if not changed:
            return False
        own = {
            name: mod.__file__
            for name, mod in list(sys.modules.items())
            if getattr(mod, "__file__", None) and name not in ("__main__", "lyn") and not name.startswith("lyn.") and os.path.abspath(mod.__file__ or "") in {*before, *now}
        }
        if not changed & {os.path.abspath(f or "") for f in own.values()}:
            return False
        importlib.invalidate_caches()
        self._take_out(os.path.abspath(file or "") for file in own.values())
        for name, file in own.items():
            del sys.modules[name]
            with contextlib.suppress(OSError, NotImplementedError):
                # (Python tells an edited file from its .pyc by the second and the size only)
                os.unlink(importlib.util.cache_from_source(file or ""))
        names = "|".join(re.escape(n) for n in sorted({part for name in own for part in name.split(".")}))
        self._outdated |= {f for f, cf in self.compiled_files.items() if re.search(rf"\b(?:{names})\b", cf.python_code)}
        return True

    @staticmethod
    def _take_out(files: Iterable[str]) -> None:
        """Before these files run again: the tasks and listeners they registered the last time go."""
        gone = set(files)
        Schedule._tasks[:] = [task for task in Schedule._tasks if task.source not in gone]
        for name, entries in list(Events._listeners.items()):
            Events._listeners[name] = [entry for entry in entries if entry["source"] not in gone]

    def _drop_bootstrap_middlewares(self) -> None:
        old, self._bootstrap_middlewares = self._bootstrap_middlewares, []
        self._bootstrap_calls = []
        if self.app is not None and old:
            self.app._middlewares[:] = [m for m in self.app._middlewares if not any(m is o for o in old)]

    def _discover_files(self) -> list[str]:
        return discover(self.config.source_paths, self.config.cache_path)

    def _load_compiled_module(self, cf: CompiledFile) -> types.ModuleType:
        mod = types.ModuleType(cf.module_name)
        mod.__file__ = cf.file
        code_obj = compile_module(cf.python_code, cf.file)
        try:
            exec(code_obj, mod.__dict__)
        except Exception as exc:  # noqa: BLE001 - any error while the file loads is reported at its line
            # The top-level code of the file failed (a NameError, an import that fails...): reported like a compile
            # error, at the file's own line, instead of a traceback on every request.
            line = 1
            tb = exc.__traceback__
            while tb is not None:
                if tb.tb_frame.f_code.co_filename == cf.file:
                    line = tb.tb_lineno
                tb = tb.tb_next
            raise CompileError(f"{type(exc).__name__}: {exc} (while loading the file)", file=cf.file, line=line) from exc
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
                if fn.service is not None:
                    self.server_registry.register_service(fn.name, mod, fn)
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
            if Analyzer.has_middleware(comp.ast_node) and not self._answers_requests(cf.file, comp):
                errors.append((comp, f"@middleware does nothing on <{comp.name}>, which isn't a page or a Layout: put it on the page"))
            for p in comp.params:
                if p.default_code is None and _query_type(p) is not None:
                    errors.append((comp, f"{p.name}: Query[...] needs a default, for a URL without it: {p.name}: {p.annotation} = ..."))
            if comp.rate_limit is not None and not self._answers_requests(cf.file, comp):
                errors.append((comp, f"@rate_limit does nothing on <{comp.name}>, which isn't a page or a Layout: put it on the page"))
        for fn in cf.functions:
            guarded = fn.auth or fn.rate_limit or any(p.enforce for p in fn.permissions) or Analyzer.has_middleware(fn.ast_node)
            requested = fn.route or fn.admin or fn.service or fn.called_from_handlers
            if guarded and not requested:
                errors.append((
                    fn,
                    f"the guard on {fn.name}() never runs: it checks calls from outside, and only the app's own code can "
                    "call this function. Put it on the page, component or server function that does",
                ))
        return [CompileError(msg, file=cf.file, line=node.line, col=node.col) for node, msg in errors]

    def _same_names(self, files: dict[str, CompiledFile]) -> list[CompileError]:
        """The browser calls a server function by its name alone: of two with one name, the one loaded last would replace
        the other, with its guards (a @permission on one, none on the other). The same for components that other files
        embed, when their guards differ. Pages and layouts are known by their folder, so each folder may have an Index."""
        errors = self._two_extensions(files)
        seen: dict[str, tuple[str, Any]] = {}

        def add(what: str, kind: str, node: Any, file: str) -> None:
            if what not in seen:
                seen[what] = (file, node)
                return
            first_file, first = seen[what]
            if kind == "component" and self._guards_of(first) == self._guards_of(node):
                return
            place = f"{os.path.relpath(first_file, self.config.root)}:{first.line}"
            errors.append(CompileError(
                f"{what} is also defined at {place}. A {kind} is known by its name in the whole app, so one would replace "
                "the other (and its guards). Give one of them another name",
                file=file, line=node.line, col=node.col,
            ))

        for file, cf in sorted(files.items()):
            for comp in cf.components:
                if not self._answers_requests(file, comp):
                    add(f"<{comp.name}>", "component", comp, file)
            for fn in cf.functions:
                if fn.called_from_handlers or fn.service is not None:
                    add(f"{fn.name}()", "server function", fn, file)
        return errors

    def _two_extensions(self, files: dict[str, CompiledFile]) -> list[CompileError]:
        """What is there twice, in files of the two extensions: a component, or a page, a layout or a 404 page for the
        same place. (Somebody who renames files one by one, or whose generator doesn't know the other name.)"""
        errors = []
        seen: dict[tuple[str, str], str] = {}
        pages_dir = str(self.config.pages_path or "")
        for file, cf in sorted(files.items()):
            things = [(stem(self.rel_path(file)).replace(os.sep, "/"), "", 1)]
            for comp in cf.components:
                if not self._answers_requests(file, comp):
                    things.append((f"the component {comp.name}", "", comp.line))
                elif comp.route is None and comp.name in ("Layout", "NotFound"):
                    things.append((f"the {comp.name}", os.path.dirname(file) if comp.name == "Layout" else "", comp.line))
                else:
                    address = comp.route.path if comp.route is not None else self._derive_page_pattern(file, pages_dir, comp)
                    if address:
                        things.append((f"the page {address}", "", comp.line))
            for what, where, line in things:
                other = seen.setdefault((what, where), file)
                if extension(other) != extension(file):
                    there, here = (self.rel_path(f).replace(os.sep, "/") for f in (other, file))
                    errors.append(CompileError(f"There are two files for {what}, {there} and {here}: keep one of them", file=file, line=line))
                    break
        return errors

    @staticmethod
    def _guards_of(node: Any) -> tuple[Any, ...]:
        return (node.auth, node.rate_limit, tuple(node.permissions))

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
        rel = stem(file_path)[len(pages_dir + os.sep) :]
        segs: list[str] = []
        for s in rel.split(os.sep):
            kebab = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1-\2", s)
            kebab = re.sub(r"([a-z\d])([A-Z])", r"\1-\2", kebab).replace("_", "-").lower()
            segs.append(kebab)

        base = os.path.basename(rel)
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

    def _build_route_kwargs(
        self, comp_def: ComponentDef, params: dict[str, str], request: Any = None
    ) -> dict[str, Any]:
        """A page's arguments: its path parameters, converted as endpoint arguments are, and a parameter named
        `request` (the Request), and those annotated `Query[...]`, from the query string (a value that isn't one keeps
        the default). Others keep their defaults: a URL never sets them, so a visitor can't turn on
        `def Report(show_all: bool = False)`."""
        from .errors import RpcError
        from .runtime.server_registry import coerce_argument, parse_annotation

        kwargs: dict[str, Any] = {}
        for p in comp_def.params:
            if p.kind in ("rest", "keyrest") or p.name == "children":
                continue
            if p.name in params:
                kwargs[p.name] = coerce_argument(p, params[p.name])
            elif p.name == "request":
                kwargs[p.name] = request
            elif request is not None and p.name in request.query and (wanted := _query_type(p)) is not None:
                several = parse_annotation(wanted)[0] in ("list", "tuple")
                try:
                    kwargs[p.name] = coerce_argument(
                        replace(p, annotation=wanted), request.query_lists[p.name] if several else request.query[p.name]
                    )
                except RpcError:
                    pass
        return kwargs

    def _layout_key(self, mod: Any, name: str) -> str:
        """A layout's name in <lyn-slot data-pe-slot> and <meta name="lyn-layouts">: its file, relative to the pages
        directory and without its extension, and the component ("layout:Layout", "admin/layout:Layout")."""
        file = getattr(mod, "__file__", "") or ""
        pages = str(self.config.pages_path or "")
        rel = stem(os.path.relpath(file, pages) if pages and file else file)
        return rel.replace(os.sep, "/") + ":" + name

    @staticmethod
    def _slot(key: str, content: Any) -> RawHtml:
        return RawHtml(f'<lyn-slot data-pe-slot="{RawHtml.escape(key)}">{content}</lyn-slot>')

    def _wrap_document(
        self,
        body_html: str,
        page_snap: dict[str, Any],
        scripts: str,
        *,
        csrf_token: str | None = None,
        layouts: list[str] | None = None,
    ) -> str:
        low = body_html.lstrip().lower()
        if low.startswith("<!doctype") or low.startswith("<html"):
            return body_html

        from .permissions import Permissions

        title = RawHtml.escape(page_snap.get("title") or self.config.title)
        head_tags = "\n".join(page_snap.get("head") or [])
        csrf_meta = f'<meta name="csrf-token" content="{RawHtml.escape(csrf_token)}">' if csrf_token else ""
        rpc_meta = (
            f'<meta name="lyn-rpc" content="{RawHtml.escape(self.config.rpc_path)}">'
            if self.config.rpc_path != "/_lyn/rpc"
            else ""
        )
        nav_meta = (
            '<meta name="lyn-navigation" content="spa">\n'
            f'<meta name="lyn-layouts" content="{RawHtml.escape(",".join(layouts or []))}">\n'
            f'<meta name="lyn-version" content="{BrowserRuntime.version()}">\n'
            "<style>lyn-slot{display:contents}</style>"
            if self.config.navigation == "spa"
            else ""
        )
        hmr_meta = '<meta name="lyn-hmr" content="/_lyn/hmr">' if self.config.hmr_enabled() else ""
        perms_meta = ""
        # Only the browser code of a page that asks for a permission reads the list: others don't look for the roles
        if "is_allowed" in scripts and Permissions.is_active():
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
