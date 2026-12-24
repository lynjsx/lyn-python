"""JSX AST node definitions for .lynpy templates."""

from __future__ import annotations

import ast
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


def parse_expression(code: str) -> ast.Expression:
    """The code between the braces of `{...}`, parsed. As inside brackets, it may go on over several lines
    (`{note and` ... `<b>{note}</b>}`), which Python's own parser takes for a mistake."""
    try:
        return ast.parse(code, mode="eval")
    except SyntaxError:
        if "\n" not in code:
            raise
    tree = ast.parse(f"({code}\n)", mode="eval")
    for node in ast.walk(tree):  # back to the columns in `code`, which begins after the bracket
        if getattr(node, "lineno", 0) == 1:
            node.col_offset -= 1  # type: ignore[attr-defined]
        if getattr(node, "end_lineno", 0) == 1:
            node.end_col_offset -= 1  # type: ignore[attr-defined]
    return tree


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
