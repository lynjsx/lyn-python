"""Request-scoped reactive Page metadata (`Page.title`, `Page.head`, `Page.meta`, `Page.path`, `Page.redirect`)."""

from __future__ import annotations

from contextvars import ContextVar
from typing import Any

from .raw_html import RawHtml

_page_state: ContextVar[dict[str, Any] | None] = ContextVar("lyn_page_state", default=None)


def _get_state() -> dict[str, Any]:
    st = _page_state.get()
    if st is None:
        st = {"title": None, "head": [], "path": "/", "status": 200, "redirect": None, "allow_external": False}
        _page_state.set(st)
    return st


class Page:
    @classmethod
    def reset(cls, path: str = "/") -> None:
        _page_state.set(
            {"title": None, "head": [], "path": path or "/", "status": 200, "redirect": None, "allow_external": False}
        )

    @classmethod
    def title(cls, value: str | None = None) -> str | None:
        st = _get_state()
        if value is not None:
            st["title"] = str(value)
        return st["title"]

    @classmethod
    def head(cls, html: str | None = None) -> list[str]:
        st = _get_state()
        if html:
            tag = str(html).strip()
            if tag and tag not in st["head"]:
                st["head"].append(tag)
        return list(st["head"])

    @classmethod
    def meta(cls, name: str, content: str, property_attr: bool = False) -> None:
        attr = "property" if property_attr else "name"
        cls.head(f'<meta {attr}="{RawHtml.escape(name)}" content="{RawHtml.escape(content)}">')

    @classmethod
    def path(cls) -> str:
        return str(_get_state()["path"])

    @classmethod
    def status(cls, code: int | None = None) -> int:
        st = _get_state()
        if code is not None:
            st["status"] = int(code)
        return int(st["status"])

    @classmethod
    def redirect(cls, url: str, status: int = 302, *, allow_external: bool = False) -> None:
        """Redirects to a path on this site; another host needs `allow_external=True` (see Response.redirect)."""
        st = _get_state()
        st["redirect"] = str(url)
        st["status"] = int(status)
        st["allow_external"] = bool(allow_external)

    @classmethod
    def snapshot(cls) -> dict[str, Any]:
        st = _get_state()
        return {
            "title": st["title"],
            "head": list(st["head"]),
            "path": st["path"],
            "status": st["status"],
            "redirect": st["redirect"],
            "allow_external": bool(st.get("allow_external")),
        }
