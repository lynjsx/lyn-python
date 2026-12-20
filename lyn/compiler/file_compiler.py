"""High-level single-file compiler for .lynpy templates."""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass, field
from typing import Any

from .analyzer import Analyzer, ComponentDef, FunctionDef
from .browser_components import BrowserComponents
from .js_emitter import JsEmitter
from .py_emitter import PyEmitter


@dataclass
class CompiledFile:
    file: str
    module_name: str
    python_code: str
    js_code: str
    marked_js: str = ""  # js_code with the lines it came from, for the dev server (see source_map.py)
    component_js: dict[str, str] = field(default_factory=dict)
    components: list[ComponentDef] = field(default_factory=list)
    functions: list[FunctionDef] = field(default_factory=list)
    used_modules: list[str] = field(default_factory=list)
    used_py: list[str] = field(default_factory=list)
    fingerprint: str = ""
    used_components: dict[str, tuple[int, int]] = field(default_factory=dict)
    browser_components: dict[str, dict[str, Any]] = field(default_factory=dict)


class FileCompiler:
    @classmethod
    def compile_source(cls, source: str, file: str = "<eval>", module_name: str | None = None) -> CompiledFile:
        return cls(source, file=file, module_name=module_name).compile()

    @classmethod
    def compile_file(cls, path: str, module_name: str | None = None) -> CompiledFile:
        with open(path, "r", encoding="utf-8") as fh:
            source = fh.read()
        return cls.compile_source(source, file=path, module_name=module_name)

    def __init__(self, source: str, file: str = "<eval>", module_name: str | None = None) -> None:
        self._source = str(source)
        self._file = file
        self._fingerprint = hashlib.sha256(self._source.encode("utf-8")).hexdigest()[:12]
        self._module_name = module_name or self._derive_module_name(file, self._fingerprint)

    def compile(self) -> CompiledFile:
        analysis = Analyzer(self._source, file=self._file).analyze()
        py_res = PyEmitter(analysis, module_name=self._module_name).emit()
        js_res = JsEmitter(analysis, py_res.island_plans).emit()

        compiled = CompiledFile(
            file=self._file,
            module_name=self._module_name,
            python_code=py_res.finish(),
            js_code=js_res.js_code,
            marked_js=js_res.marked_js,
            component_js=js_res.component_js,
            components=analysis.components,
            functions=analysis.functions,
            used_modules=js_res.used_modules,
            used_py=js_res.used_py,
            fingerprint=self._fingerprint,
            used_components=js_res.used_components,
            browser_components=js_res.browser_components,
        )
        # (tags of other files' components are checked when the project is put together)
        for error in BrowserComponents([compiled], partial=True).errors():
            raise error
        return compiled

    def _derive_module_name(self, file: str, fp: str) -> str:
        base = os.path.basename(file)
        if base.endswith(".lynpy"):
            base = base[:-6]
        clean = re.sub(r"[^A-Za-z0-9]", "_", base).strip("_") or "page"
        return f"lyn_compiled_{clean}_{fp}"
