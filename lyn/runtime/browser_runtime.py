"""Assembles the exact minimal JS scripts for a page:
- 0 bytes if no interactive islands rendered (unless SPA nav / HMR explicitly enabled)
- Includes ONLY the runtime modules (`blocks`, `components`, `context`, `live`, `call`, `server`)
  and ONLY the tree-shaken Python helpers (`py.json`) actually used by islands on this page!
"""

from __future__ import annotations

import hashlib
import json
import os
from collections import deque
from typing import Any

from ..compiler.source_map import debug_code, script_url

_HERE = os.path.dirname(os.path.abspath(__file__))
# Next to this file in an installed package, runtime/dist at the top of the repository in a checkout.
DIST_DIR = os.path.join(_HERE, "dist")
if not os.path.isdir(DIST_DIR):
    DIST_DIR = os.path.abspath(os.path.join(_HERE, "..", "..", "runtime", "dist"))
INLINE_MODULES = ("blocks", "components", "context", "live", "call", "server")
SERVED_ASSETS = frozenset({"lyn.js", "nav.js", "hmr.js"})


class BrowserRuntime:
    _cache: dict[str, str] = {}
    _py_catalog: dict[str, Any] | None = None

    @classmethod
    def dist_file(cls, name: str) -> str:
        if name not in cls._cache:
            path = os.path.join(DIST_DIR, name)
            with open(path, "r", encoding="utf-8") as fh:
                cls._cache[name] = fh.read()
        return cls._cache[name]

    @classmethod
    def version(cls) -> str:
        """A fingerprint of the browser runtime a page uses (<meta name="lyn-version">). SPA navigation swaps a page in
        place only when the next page has the same one; after a deploy that changes the runtime it loads the page in
        full, so the new scripts run."""
        if "__version__" not in cls._cache:
            digest = hashlib.sha256()
            for name in sorted(SERVED_ASSETS | {f"{m}.js" for m in INLINE_MODULES} | {"py.json"}):
                digest.update(name.encode() + b"\0" + cls.dist_file(name).encode("utf-8") + b"\0")
            cls._cache["__version__"] = digest.hexdigest()[:16]
        return cls._cache["__version__"]

    @classmethod
    def py_catalog(cls) -> dict[str, Any]:
        if cls._py_catalog is None:
            cls._py_catalog = json.loads(cls.dist_file("py.json"))
        return cls._py_catalog

    @classmethod
    def asset_content(cls, name: str) -> str | None:
        safe = os.path.basename(name)
        if safe not in SERVED_ASSETS:
            return None
        return cls.dist_file(safe)

    @classmethod
    def py_bundle_for(cls, used_helpers: list[str] | set[str] | None) -> str:
        if not used_helpers:
            return ""
        cat = cls.py_catalog()
        fns: dict[str, str] = cat.get("functions") or {}
        helpers: dict[str, str] = cat.get("helpers") or {}
        needs: dict[str, list[str]] = cat.get("needs") or {}

        needed_fns: list[str] = []
        needed_fns_set: set[str] = set()
        needed_helpers: list[str] = []
        needed_helpers_set: set[str] = set()

        q: deque[str] = deque(dict.fromkeys(str(h) for h in used_helpers))
        while q:
            item = q.popleft()
            if item in fns and item not in needed_fns_set:
                needed_fns_set.add(item)
                needed_fns.append(item)
                for dep in needs.get(item, []):
                    q.append(dep)
            elif item in helpers and item not in needed_helpers_set:
                needed_helpers_set.add(item)
                needed_helpers.append(item)
                for dep in needs.get(item, []):
                    q.append(dep)

        if not needed_fns:
            return ""

        helper_code = ";".join(helpers[k] for k in needed_helpers)
        fn_code = ",".join(fns[k] for k in needed_fns)
        sep = ";" if helper_code else ""
        body = f"{helper_code}{sep}const py={{{fn_code}}};return py;"
        return (
            f"__pe.py=Object.assign(__pe.py||{{}},"
            f"(({cat['params']})=>{{{body}}})({{php:__pe.php,global:window}}));"
        )

    @classmethod
    def scripts_for(
        cls,
        *,
        compiled_files: list[Any],
        islands: list[dict[str, Any]],
        assets_path: str = "/_lyn/assets",
        spa: bool = False,
        hot: bool = False,
        root: str | None = None,
    ) -> str:
        """`hot`: the dev server's page, where each file's code is a script of its own with a source map, for
        breakpoints. `root`: the project's folder, which their names are relative to."""
        if not islands and not spa and not hot:
            return ""

        parts: list[str] = []
        used_mods: set[str] = set()
        used_py: set[str] = set()
        comp_js_seen: set[str] = set()
        island_scripts: list[str] = []
        shown: dict[str, Any] = {}

        if islands:
            by_file = {cf.file: cf for cf in compiled_files}
            for isl in islands:
                cf = by_file.get(isl["file"])
                if cf is None:
                    continue
                used_mods.update(cf.used_modules)
                used_py.update(cf.used_py)
                shown[cf.file] = cf
                if cf.file not in comp_js_seen:
                    comp_js_seen.add(cf.file)
                    if cf.js_code.strip():
                        island_scripts.append(
                            debug_code(cf.marked_js, cf.file, script_url(cf.file, root)) if hot else cf.js_code
                        )

        # The components in markup the browser renders, from these files and others
        if any(cf.used_components for cf in shown.values()):
            from ..compiler.browser_components import BrowserComponents
            from ..permissions import Permissions

            def mapped(cf: Any, name: str, unit: dict[str, Any]) -> str:
                return debug_code(unit["marked"], cf.file, script_url(cf.file, root, name))

            comp_js, mods, py = BrowserComponents(compiled_files).for_files(
                shown.values(), Permissions.allowed, mapped if hot else None
            )
            used_mods |= mods
            used_py |= py
            island_scripts[:0] = comp_js

        def asset(name: str) -> str:
            # With the version in the address, a browser that kept an older runtime loads this one
            return f'<script data-lyn-runtime src="{assets_path}/{name}.js?v={cls.version()}"></script>'

        parts.append(asset("lyn"))
        if spa or "nav" in used_mods or hot:
            parts.append(asset("nav"))
        if hot:
            parts.append(asset("hmr"))

        inline: list[str] = []
        for mod in INLINE_MODULES:
            if mod in used_mods:
                inline.append(cls.dist_file(f"{mod}.js").strip())

        py_js = cls.py_bundle_for(sorted(used_py))
        if py_js:
            inline.append(py_js)
        scripts = [*(["\n".join(inline)] if inline else []), *island_scripts] if hot else ["\n".join([*inline, *island_scripts])]
        for js in scripts:
            if js:
                safe_js = js.replace("</script", "<\\/script")
                parts.append(f"<script data-lyn-components>{safe_js}</script>")

        return "\n".join(parts)
