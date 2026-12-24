"""Trusted HTML wrapper and XSS-safe attribute/text rendering with browser parity."""

from __future__ import annotations

import html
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
    {
        "href", "xlink:href", "src", "action", "formaction", "poster", "cite", "data", "codebase",
        "background", "ping", "srcset", "longdesc", "manifest", "dynsrc", "lowsrc",
    }
)
# The attributes that may also hold a data:image/* URL: an image can't run script (an SVG as an <img> can't).
IMAGE_URL_ATTRS: frozenset[str] = frozenset({"src", "poster", "srcset"})
# Attributes holding a list of URLs: every one is checked.
URL_LIST_ATTRS: frozenset[str] = frozenset({"srcset", "ping"})
# Attributes whose value is parsed as a whole HTML document: escaping can't make an untrusted value safe.
HTML_ATTRS: frozenset[str] = frozenset({"srcdoc"})

SAFE_SCHEMES: frozenset[str] = frozenset({"http", "https", "mailto", "tel", "sms", "blob"})
STRING_BOOLEANS: frozenset[str] = frozenset({"draggable", "spellcheck", "contenteditable"})

_SCHEME_RE = re.compile(r"^([a-z][a-z0-9+.-]*):", re.IGNORECASE)
_CAMEL_RE = re.compile(r"([A-Z])")
_CSS_ESC_RE = re.compile(r"\\[\s\S]?|[;{}]")
_OPTION_RE = re.compile(r"""(<option)((?:\s(?:[^>"']|"[^"]*"|'[^']*')*)?)>(.*?)(?=</?(?:option|optgroup|select)\b|\Z)""", re.IGNORECASE | re.DOTALL)
_ATTR_RE = re.compile(r"""\s+([^\s=>"']+)(?:\s*=\s*("[^"]*"|'[^']*'|[^\s>"']+))?""")
_TAG_RE = re.compile(r"<!--.*?-->|<[^>]*>", re.DOTALL)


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
    def safe_url(url: str, *, allow_image_data: bool = True) -> str:
        """`url`, or about:blank when its scheme could run script (javascript:, vbscript:, data: other than
        data:image/*). Browsers skip leading spaces and control characters and drop tabs and newlines, so this does
        too before reading the scheme. `allow_image_data=False` refuses data:image/* as well."""
        bare = re.sub(r"^[\x00-\x20]+", "", url).replace("\t", "").replace("\n", "").replace("\r", "")
        m = _SCHEME_RE.match(bare)
        if not m:
            return url
        scheme = m.group(1).lower()
        if scheme in SAFE_SCHEMES or (allow_image_data and scheme == "data" and bare.lower().startswith("data:image/")):
            return url
        return "about:blank"

    @classmethod
    def safe_url_attr(cls, name: str, value: str) -> str:
        """An URL attribute's value made safe: data:image/* only where an image goes (src, poster, srcset), and
        every URL of a list attribute (srcset, ping) checked; one unsafe URL makes the whole value about:blank."""
        lower = name.lower()
        allow_image = lower in IMAGE_URL_ATTRS
        if lower in URL_LIST_ATTRS:
            for cand in value.split(","):
                fields = cand.split()
                urls = fields if lower == "ping" else fields[:1]
                if any(cls.safe_url(u, allow_image_data=allow_image) != u for u in urls):
                    return "about:blank"
            return value
        return cls.safe_url(value, allow_image_data=allow_image)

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
    def textarea_value(cls, val: Any) -> str:
        """<textarea value={x}>: the value as the textarea's content, escaped (a textarea has no value attribute).
        It starts with a newline, which the HTML parser drops, so a value that starts with one keeps it."""
        return "\n" + cls.escape(cls._field_text(val))

    @staticmethod
    def _field_text(val: Any) -> str:
        """The value of a form field as the browser runtime writes it: True is "1", False and None are empty."""
        return "" if val is None or val is False else "1" if val is True else str(val)

    @classmethod
    def select_options(cls, val: Any, options: RawHtml) -> str:
        """<select value={x}>: its options, the one with that value `selected` (a select has no value attribute). A
        list, for `multiple`, selects each of its values."""
        several = isinstance(val, (list, tuple, set, frozenset))
        wanted = {cls._field_text(v) for v in val} if several else {cls._field_text(val)}
        found = False

        def mark(m: re.Match[str]) -> str:
            nonlocal found
            value = None
            attrs = ""
            for attr in _ATTR_RE.finditer(m.group(2)):
                name = attr.group(1).lower()
                if name == "value" and value is None:
                    value = html.unescape((attr.group(2) or "").strip("\"'"))
                attrs += "" if name == "selected" else attr.group()
            if value is None:
                value = " ".join(html.unescape(_TAG_RE.sub("", m.group(3))).split())
            if value in wanted and (several or not found):
                found = True
                attrs += " selected"
            return f"{m.group(1)}{attrs}>{m.group(3)}"

        return _OPTION_RE.sub(mark, options.html)

    @staticmethod
    def inner_html(val: Any) -> str:
        """html={x}: the trusted markup x, or nothing for None and False."""
        return "" if val is None or val is False else str(val)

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
            val_str = cls.safe_url_attr(lower, val_str)

        return f' {name}="{cls.escape(val_str)}"'
