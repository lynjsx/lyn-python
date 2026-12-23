"""Built-in and shareable UI components (`lynpy ui:list`, `ui:add`, `ui:export`, `ui:install`).

The built-in components (DataTable, Pagination, VirtualList, CrudPanel) ship with lyn-python as `.lynpy`
source. `add()` copies one into your app, usually `ui/components/`, where it is yours to change. `export()`
packages any `.lynpy` file as a `.lyn-ui.json` bundle to share; `install()` puts a bundle into your app.

Bundles use the same `lyn-ui/v1` schema as Lyn PHP, plus `"language": "python"`. A bundle made for another
Lyn port (a `.lyn` PHP component, a `.lynj` Java one) is refused instead of being written as Python.
Components are found by name across all of the project's sources, so a component is installed once per app.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, Callable, Iterable

from .._sources import EXTENSIONS, discover, stem, target
from .._sources import extension as source_extension
from ..compiler.file_compiler import FileCompiler
from ..config import Config
from ..errors import CompileError, LynError

SCHEMA = "lyn-ui/v1"
LANGUAGE = "python"
EXTENSION = ".lynpy"
BUNDLE_EXTENSION = ".lyn-ui.json"
MAX_BUNDLE_BYTES = 2 * 1024 * 1024

COMPONENTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "components")

_CATALOG: list[dict[str, Any]] = [
    {
        "name": "DataTable",
        "version": "1.0.0",
        "category": "Data",
        "description": "Advanced data table with live search, column sorting, row selection, per-page selector, and pagination.",
        "tags": ["table", "list", "sort", "search", "pagination"],
    },
    {
        "name": "Pagination",
        "version": "1.0.0",
        "category": "Navigation",
        "description": "Windowed page navigation bar with ellipsis, Prev/Next, and item range summary.",
        "tags": ["pagination", "navigation", "ssr", "spa"],
    },
    {
        "name": "VirtualList",
        "version": "1.0.0",
        "category": "Data",
        "description": "High-performance virtualized list rendering only visible rows (+ overscan) for 10,000+ items.",
        "tags": ["virtual", "list", "performance", "scroll"],
    },
    {
        "name": "CrudPanel",
        "version": "1.0.0",
        "category": "CRUD",
        "description": "Interactive CRUD panel with search, pagination, inline Create/Edit form with validation, and Delete.",
        "tags": ["crud", "table", "form", "admin"],
    },
]

_NAME_RE = re.compile(r"[^A-Za-z0-9_]")


class UiError(LynError):
    """A UI kit operation that could not be done: unknown component, bad bundle, file already there."""


class UiKit:
    SCHEMA = SCHEMA
    LANGUAGE = LANGUAGE

    @staticmethod
    def catalog() -> dict[str, dict[str, Any]]:
        """The built-in components, by name: name, version, category, description, tags and source file."""
        return {
            item["name"]: {**item, "tags": list(item["tags"]), "file": os.path.join(COMPONENTS_DIR, item["name"] + EXTENSION)}
            for item in _CATALOG
        }

    @classmethod
    def find(cls, component: str) -> dict[str, Any]:
        for name, entry in cls.catalog().items():
            if name.lower() == str(component).strip().lower():
                return entry
        raise UiError(f"Unknown UI component '{component}'. Available: {', '.join(cls.catalog())}")

    @classmethod
    def source(cls, component: str) -> str:
        with open(cls.find(component)["file"], "r", encoding="utf-8") as fh:
            return fh.read()

    @classmethod
    def add(
        cls, component: str, dest_dir: str, overwrite: bool = False, problem: Callable[[], str | None] | None = None, extension: str = EXTENSIONS[0]
    ) -> str:
        """Copies a built-in component into dest_dir and returns the written file's path. `problem`, `extension`: see _write."""
        entry = cls.find(component)
        return cls._write(entry["name"], cls.source(entry["name"]), dest_dir, overwrite, problem, extension)

    @classmethod
    def export(
        cls, lynpy_file: str, out_file: str | None = None, meta: dict[str, Any] | None = None, *, project: Any = None
    ) -> dict[str, Any]:
        """Packages a `.lynpy` file as a shareable bundle, after checking that it compiles.

        meta may give name, version, description, author, license and tags. Writes the bundle to out_file
        when one is given, and returns it either way. `project`: the one the file is in; the bundle then names the
        project's other components that it uses, under `requires`.
        """
        meta = dict(meta or {})
        if not os.path.isfile(lynpy_file):
            raise UiError(f"Component file not found: {lynpy_file}")
        if not source_extension(lynpy_file):
            raise UiError(f"Only {' and '.join('.' + e for e in EXTENSIONS)} files can be exported: {lynpy_file}")
        with open(lynpy_file, "r", encoding="utf-8") as fh:
            source = fh.read()
        names = cls._component_names(source, lynpy_file)
        if not names:
            raise UiError(f"No components (Capitalized functions) found in {lynpy_file}")

        name = cls.sanitize_name(str(meta.get("name") or stem(os.path.basename(lynpy_file))))
        tags = meta.get("tags")
        bundle = {
            "schema": SCHEMA,
            "language": LANGUAGE,
            "name": name,
            "version": str(meta.get("version") or "1.0.0"),
            "description": str(meta.get("description") or f"Shareable Lyn UI component ({name})"),
            "author": str(meta.get("author") or ""),
            "license": str(meta.get("license") or "MIT"),
            "tags": [str(t) for t in tags] if isinstance(tags, (list, tuple)) else ["lyn-ui", "python"],
            "components": names,
            "source": source,
        }
        if project is not None and (uses := cls._uses(project, lynpy_file)):
            bundle["requires"] = uses
        if out_file:
            parent = os.path.dirname(os.path.abspath(out_file))
            os.makedirs(parent, exist_ok=True)
            with open(out_file, "w", encoding="utf-8") as fh:
                json.dump(bundle, fh, indent=4, ensure_ascii=False)
                fh.write("\n")
        return bundle

    @staticmethod
    def _uses(project: Any, lynpy_file: str) -> list[str]:
        """The components of the project's other files that a file renders."""
        parts = project.graph()["components"]
        here = {p["id"] for p in parts if p["file"] == project.rel_path(lynpy_file)}
        used = {r["component"] for p in parts if p["id"] in here for r in p["renders"]} - here
        return sorted({p["name"] for p in parts if p["id"] in used})

    @classmethod
    def install(
        cls, path_or_json: str, dest_dir: str, overwrite: bool = False, problem: Callable[[], str | None] | None = None,
        have: Iterable[str] | None = None, extension: str = EXTENSIONS[0],
    ) -> str:  # fmt: skip
        """Installs a `.lyn-ui.json` bundle (a file path or the JSON itself) into dest_dir.

        The bundle's source must compile as `.lynpy` before anything is written. Installing a component
        means its code will run in your app: install bundles only from people you trust. `problem`, `extension`: see _write.
        `have`: the components the app has, to refuse a bundle that needs others.
        """
        raw = str(path_or_json)
        if os.path.isfile(raw):
            if os.path.getsize(raw) > MAX_BUNDLE_BYTES:
                raise UiError(f"UI bundle is larger than {MAX_BUNDLE_BYTES} bytes: {raw}")
            with open(raw, "r", encoding="utf-8") as fh:
                raw = fh.read()
        elif len(raw.encode("utf-8")) > MAX_BUNDLE_BYTES:
            raise UiError(f"UI bundle is larger than {MAX_BUNDLE_BYTES} bytes")
        try:
            bundle = json.loads(raw)
        except (ValueError, RecursionError) as exc:
            raise UiError(f"Invalid .lyn-ui.json bundle: {exc}") from exc

        if not isinstance(bundle, dict) or bundle.get("schema") != SCHEMA:
            raise UiError(f"Unsupported UI bundle schema (expected {SCHEMA})")
        source = bundle.get("source")
        if not isinstance(source, str) or source.strip() == "":
            raise UiError("UI bundle is missing component source")
        language = bundle.get("language")
        if language is not None and str(language).lower() != LANGUAGE:
            raise UiError(f"This bundle is a {language} component; lyn-python installs only {LANGUAGE} components")
        if language is None and source.lstrip().startswith("<?php"):
            raise UiError("This bundle is a Lyn PHP (.lyn) component; lyn-python installs only its own")

        name = cls.sanitize_name(str(bundle.get("name") or ""))
        if not cls._component_names(source, f"{name}.{extension}"):
            raise UiError(f"UI bundle '{name}' has no components (Capitalized functions)")
        requires = bundle.get("requires")
        if have is not None and isinstance(requires, list):
            missing = [r for r in dict.fromkeys(map(str, requires)) if r not in set(have)]
            if missing:
                raise UiError(f"{name} needs {', '.join(missing)}, which this project doesn't have: install that first")
        return cls._write(name, source, dest_dir, overwrite, problem, extension)

    @classmethod
    def names_in(cls, target: str) -> list[str] | None:
        """The components of an app's source files, or None when one of them doesn't compile."""
        cfg = Config.load_file(target)
        try:
            files = discover(cfg.source_paths, cfg.cache_path)
            return [c.name for f in files for c in FileCompiler.compile_file(f).components]
        except CompileError:
            return None

    @staticmethod
    def components_dir(target: str | None = None) -> str:
        """Where `ui:add` and `ui:install` put components: `components/` in the project's first source
        folder that is not the pages folder (a component under pages/ would become a page)."""
        cfg = Config.load_file(target or os.getcwd())
        if cfg.components_path:
            return cfg.components_path
        pages = cfg.pages_path
        for src in cfg.source_paths:
            if pages and (src == pages or src.startswith(pages + os.sep)):
                continue
            return os.path.join(src, "components")
        raise UiError(
            "No source folder outside the pages folder to put components in: add one to \"sources\" in lyn.json "
            "(for example \"ui\")"
        )

    @staticmethod
    def sanitize_name(name: str) -> str:
        if "/" in name or "\\" in name or ".." in name:
            raise UiError(f"Invalid component name: '{name}'")
        clean = _NAME_RE.sub("", name)
        if clean == "" or not clean[0].isalpha():
            raise UiError(f"Invalid component name: '{name}'")
        return clean[0].upper() + clean[1:]

    @staticmethod
    def _component_names(source: str, file: str) -> list[str]:
        try:
            compiled = FileCompiler.compile_source(source, file=file)
        except CompileError as exc:
            raise UiError(f"{file} does not compile: {exc}") from exc
        return [c.name for c in compiled.components]

    @classmethod
    def _write(
        cls, name: str, source: str, dest_dir: str, overwrite: bool, problem: Callable[[], str | None] | None = None,
        extension: str = EXTENSIONS[0],
    ) -> str:  # fmt: skip
        """`extension`: of a new file. One that has the other extension is the same component: it is replaced, or refused.
        `problem` is asked once the file is there: when it says why the app can't have it, all is as before."""
        safe = cls.sanitize_name(name)
        os.makedirs(dest_dir, exist_ok=True)
        path = target(dest_dir, safe, extension)
        # lexists: a dangling symlink counts too, or the component would be written wherever it points.
        exists = UiError(f"Component already exists: {path} (pass --force to overwrite)")
        if os.path.lexists(path) and not overwrite:
            raise exists
        if os.path.islink(path):
            raise UiError(f"{path} is a symlink: refusing to write through it")
        before = None
        if os.path.isfile(path):
            with open(path, "rb") as old:
                before = old.read()
        try:
            with open(path, "w" if overwrite else "x", encoding="utf-8") as fh:
                fh.write(source)
        except FileExistsError:  # made since the look above
            raise exists from None
        why = problem() if problem is not None else None
        if why is not None:
            if before is None:
                os.unlink(path)
            else:
                with open(path, "wb") as back:
                    back.write(before)
            raise UiError(f"{safe} doesn't fit in this app, so it wasn't added: {why}")
        return path
