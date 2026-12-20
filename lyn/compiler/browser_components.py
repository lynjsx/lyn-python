"""The components whose tags are in markup the browser renders (a list, a condition on state, a prop that reads state): finds
the code JsEmitter made of each, in this file or another one, for the scripts of a page, and says which tags can't be there."""

from __future__ import annotations

import json
from typing import Any, Callable, Iterable

from ..errors import CompileError


class BrowserComponents:
    def __init__(self, compiled_files: Iterable[Any], *, partial: bool = False) -> None:
        """partial: these aren't all the files, so a component that isn't in them is no error."""
        self._files = list(compiled_files)
        self._partial = partial
        self._index: dict[str, tuple[Any, dict[str, Any]]] | None = None

    def errors(self) -> list[CompileError]:
        """One for each tag the browser can't render, at its line."""
        out = []
        for cf in self._files:
            for name, (line, col) in cf.used_components.items():
                why = self._obstacle(cf, name, set())
                if why is not None:
                    out.append(CompileError(
                        f"<{name}> {why}, so the browser can't render it, and this markup is rendered by the browser when "
                        "state changes (a list, an if, or a prop that reads state). Write its markup here, or keep "
                        f"<{name}> where it always is, with props that don't change",
                        file=cf.file, line=line, col=col,
                    ))
        return out

    def for_files(
        self, files: Iterable[Any], allowed: Callable[[str], bool], code: Callable[[Any, str, dict[str, Any]], str] | None = None
    ) -> tuple[list[str], set[str], set[str]]:
        """What the browser code of these files needs besides: scripts, runtime modules and Python helpers. A component
        with a permission the visitor doesn't have comes without its code: it shows nothing. `code` gives the script of
        a component (of a file, by name) in place of its compiled code."""
        js: list[str] = []
        modules: set[str] = set()
        py: set[str] = set()
        sent: set[str] = set()

        def collect(cf: Any, name: str) -> None:
            owner, unit = self._find(cf, name)
            if unit is None or "js" not in unit:
                return
            key = unit["key"]
            if key not in sent:
                sent.add(key)
                if all(allowed(p) for p in unit["permissions"]):
                    js.append(code(owner, name, unit) if code else unit["js"])
                    modules.update(unit["modules"])
                    py.update(unit["py"])
                    for child in unit["uses"]:
                        collect(owner, child)
                else:
                    js.append(f"(__pe.comps = __pe.comps || {{}})[{json.dumps(key)}] = "
                              f"{{ name: {json.dumps(name)}, render: () => null }};")
            if owner is not cf:
                js.append(f"__pe.comps[{json.dumps(name)}] = __pe.comps[{json.dumps(key)}];")

        for cf in files:
            for name in cf.used_components:
                collect(cf, name)
        return list(dict.fromkeys(js)), modules, py

    def _obstacle(self, cf: Any, name: str, seen: set[int]) -> str | None:
        owner, unit = self._find(cf, name)
        if unit is None:
            return None if self._partial else "isn't a component of this app"
        if "why" in unit:
            return str(unit["why"])
        if id(unit) in seen:
            return None
        seen.add(id(unit))
        for child in unit["uses"]:
            why = self._obstacle(owner, child, seen)
            if why is not None:
                return f"shows <{child}>, which {why}"
        return None

    def _find(self, cf: Any, name: str) -> tuple[Any, dict[str, Any] | None]:
        """As the server finds it: in the same file first, then by its name in the project (Project.resolve_component)."""
        own = cf.browser_components.get(name)
        if own is not None:
            return cf, own
        if self._index is None:
            self._index = {n: (f, unit) for f in self._files for n, unit in f.browser_components.items()}
        return self._index.get(name) or self._index.get(name.split(".")[-1]) or (None, None)


__all__ = ["BrowserComponents"]
