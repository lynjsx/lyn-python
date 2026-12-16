"""Trusted HTML wrapper and XSS-safe attribute/text rendering with browser parity."""

from __future__ import annotations

import re
from typing import Any

BOOL_ATTRS: frozenset[str] = frozenset(
    {
        "disabled",
        "checked",
        "selected",
        "readonly",
        "required",
        "multiple",
        "hidden",
        "open",
        "autofocus",
        "novalidate",
    }
)

URL_ATTRS: frozenset[str] = frozenset(
    {"href", "xlink:href", "src", "action", "formaction", "poster", "cite", "data", "codebase"}
)
# Attributes whose value is parsed as a whole HTML document: escaping can't make an untrusted value safe.
HTML_ATTRS: frozenset[str] = frozenset({"srcdoc"})

SAFE_SCHEMES: frozenset[str] = frozenset({"http", "https", "mailto", "tel", "sms", "blob"})
STRING_BOOLEANS: frozenset[str] = frozenset({"draggable", "spellcheck", "contenteditable"})

_SCHEME_RE = re.compile(r"^([a-z][a-z0-9+.-]*):", re.IGNORECASE)
_CAMEL_RE = re.compile(r"([A-Z])")
_CSS_ESC_RE = re.compile(r"\\[\s\S]?|[;{}]")


class RawHtml:
    """Marks already-escaped or explicitly trusted HTML strings (from JSX or `raw_html()`)."""

    __slots__ = ("html",)

    def __init__(self, html: Any) -> None:
        self.html = "" if html is None else str(html)

    def __str__(self) -> str:
        return self.html

    def __html__(self) -> str:
        """Jinja2 / MarkupSafe / Django safe-HTML protocol."""
        return self.html

    def __repr__(self) -> str:
        return f"RawHtml({self.html!r})"

    @classmethod
    def wrap(cls, val: Any) -> RawHtml:
        return val if isinstance(val, cls) else cls(cls.render_value(val))

    @staticmethod
    def escape(text: Any) -> str:
        return (
            str(text)
            .replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace('"', "&quot;")
            .replace("'", "&#39;")
        )

    @staticmethod
    def safe_url(url: str) -> str:
        bare = re.sub(r"^[\x00-\x20]+", "", url).replace("\t", "").replace("\n", "").replace("\r", "")
        m = _SCHEME_RE.match(bare)
        if not m:
            return url
        scheme = m.group(1).lower()
        if scheme in SAFE_SCHEMES or (scheme == "data" and bare.lower().startswith("data:image/")):
            return url
        return "about:blank"

    @staticmethod
    def css_escape(css: str) -> str:
        return _CSS_ESC_RE.sub(lambda m: m.group(0) if len(m.group(0)) == 2 else "\\" + m.group(0), css)

    @classmethod
    def render_value(cls, val: Any) -> str:
        if val is None or val is False or val is True:
            return ""
        if isinstance(val, cls):
            return val.html
        if isinstance(val, (list, tuple)):
            return "".join(cls.render_value(v) for v in val)
        return cls.escape(val)

    @classmethod
    def join(cls, parts: list[Any]) -> RawHtml:
        return cls("".join(cls.render_value(p) for p in parts))

    @classmethod
    def attr(cls, name: str, val: Any) -> str:
        lower = name.lower()

        # String-boolean attributes (`draggable={True}` -> `draggable="true"`, `aria-expanded={False}` -> `aria-expanded="false"`)
        if isinstance(val, bool) and (lower in STRING_BOOLEANS or lower.startswith("aria-")):
            return f' {name}="{"true" if val else "false"}"'

        if val is None or val is False:
            return ""

        if lower in BOOL_ATTRS:
            return f" {name}" if bool(val) else ""

        if lower == "style" and isinstance(val, dict):
            chunks: list[str] = []
            for k, v in val.items():
                if v is None or v is False:
                    continue
                prop = _CAMEL_RE.sub(r"-\1", str(k)).lower().replace("_", "-")
                chunks.append(f"{prop}:{cls.css_escape(str(v))}")
            css = ";".join(chunks)
            return f' style="{cls.escape(css)}"' if css else ""

        if lower == "class":
            if isinstance(val, (list, tuple)):
                cls_str = " ".join(str(v) for v in val if v)
            elif isinstance(val, dict):
                cls_str = " ".join(str(k) for k, v in val.items() if v)
            else:
                cls_str = str(val)
            return f' class="{cls.escape(cls_str)}"' if cls_str else ""

        if val is True:
            return f" {name}"

        if lower in HTML_ATTRS:
            if not isinstance(val, cls):
                from ..errors import LynError

                raise LynError(f"{name}= is HTML: pass raw_html(...) for trusted markup, never user data")
            return f' {name}="{cls.escape(val.html)}"'

        val_str = str(val)
        if lower in URL_ATTRS:
            val_str = cls.safe_url(val_str)

        return f' {name}="{cls.escape(val_str)}"'
