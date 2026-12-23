"""JSX AST node definitions for .lynpy templates."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

VOID_TAGS: frozenset[str] = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)


@dataclass
class AttrNode:
    name: str
    kind: str  # "string" | "expr" | "bool"
    value: Any
    line: int
    col: int
    code_line: int = 0  # where the code of an expression starts (it may be on the line after the brace)


@dataclass
class ElementNode:
    tag: str
    attrs: list[AttrNode] = field(default_factory=list)
    children: list[Any] = field(default_factory=list)
    line: int = 1
    col: int = 1


@dataclass
class ComponentNode:
    name: str
    attrs: list[AttrNode] = field(default_factory=list)
    children: list[Any] = field(default_factory=list)
    line: int = 1
    col: int = 1


@dataclass
class FragmentNode:
    children: list[Any] = field(default_factory=list)
    line: int = 1
    col: int = 1


@dataclass
class TextNode:
    text: str
    line: int = 1
    col: int = 1


@dataclass
class ExprNode:
    code: str
    line: int = 1
    col: int = 1
    code_line: int = 0
