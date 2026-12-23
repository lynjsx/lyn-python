"""Inline JSX parser for Python (.lynpy) files.

Scans Python source containing JSX expressions (`<Tag ...>...</Tag>` and `<>...</>`)
and replaces each JSX expression with a line-preserving `(__lyn_jsx__(id)\\n...)`
placeholder so Python's standard `ast.parse()` can parse the whole file with
original line numbers intact.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from ..errors import CompileError
from .jsx_ast import (
    VOID_TAGS,
    AttrNode,
    ComponentNode,
    ElementNode,
    ExprNode,
    FragmentNode,
    TextNode,
)


@dataclass
class ParseResult:
    python_source: str
    nodes: list[Any]


EXPR_KEYWORDS: frozenset[str] = frozenset(
    {
        "return",
        "yield",
        "if",
        "elif",
        "else",
        "while",
        "for",
        "in",
        "and",
        "or",
        "not",
        "is",
        "lambda",
        "assert",
        "raise",
        "del",
        "await",
        "case",
        "match",
    }
)

STRING_PREFIX_RE = re.compile(r"^[rRuUbBfF]{1,2}(?=['\"])")
NUMBER_RE = re.compile(
    r"^(?:0[xX][0-9a-fA-F_]+|0[bB][01_]+|0[oO][0-7_]+|\d[\d_]*(?:\.\d[\d_]*)?(?:[eE][+-]?\d[\d_]*)?[jJ]?)"
)
IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*")
JSX_START_RE = re.compile(r"^<[A-Za-z][A-Za-z0-9_:-]*(?:\.[A-Z][A-Za-z0-9_]*)*(?=[\s/>])")
JSX_TAG_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_:-]*(?:\.[A-Z][A-Za-z0-9_]*)*")
JSX_ATTR_RE = re.compile(r"^[A-Za-z_:][A-Za-z0-9_.:-]*")
MULTI_OP_RE = re.compile(
    r"^(?:\*\*=|//=|<<=|>>=|:=|->|\*\*|//|==|!=|<=|>=|<<|>>|\+=|-=|\*=|/=|%=|&=|\|=|\^=|@=)"
)
# {/* a comment, whatever is in it */}, or braces with nothing but Python comments
JSX_COMMENT_RE = re.compile(r"\{\s*(?:/\*.*?\*/\s*|(?:#[^\n]*\n\s*)+)\}", re.S)
SINGLE_EXPR_OPS: frozenset[str] = frozenset("=,:;+-*/%!~<>&|^@")


def _blank_lines(code: str) -> int:
    """How many lines pass before the code begins."""
    return code[: len(code) - len(code.lstrip())].count("\n")


class JsxParser:
    def __init__(self, source: str, file: str = "<eval>") -> None:
        self._src = str(source)
        self._len = len(self._src)
        self.file = file
        self._pos = 0
        self._line = 1
        self._col = 1
        self._nodes: list[Any] = []

    def parse(self) -> ParseResult:
        out = self._scan_python(stop_on_rbrace=False)
        return ParseResult(python_source=out, nodes=self._nodes)

    def _eof(self) -> bool:
        return self._pos >= self._len

    def _peek(self, offset: int = 0) -> str:
        idx = self._pos + offset
        if 0 <= idx < self._len:
            return self._src[idx]
        return ""

    def _slice(self, length: int) -> str:
        return self._src[self._pos : self._pos + length]

    def _advance(self, n: int = 1) -> str:
        start = self._pos
        end = min(self._pos + n, self._len)
        for i in range(start, end):
            if self._src[i] == "\n":
                self._line += 1
                self._col = 1
            else:
                self._col += 1
        self._pos = end
        return self._src[start:end]

    def _error(self, msg: str, line: int | None = None, col: int | None = None) -> None:
        raise CompileError(
            msg,
            file=self.file,
            line=self._line if line is None else line,
            col=self._col if col is None else col,
        )

    def _scan_python(self, stop_on_rbrace: bool = False) -> str:
        out: list[str] = []
        expect_expr = True
        brace_depth = 0
        group_depth = 0

        while not self._eof():
            ch = self._peek()

            if stop_on_rbrace and ch == "}" and brace_depth == 0:
                break

            # Horizontal whitespace
            if ch in (" ", "\t", "\r"):
                out.append(self._advance())
                continue

            # Newlines: only reset expect_expr outside (), [], {} so multiline comparisons aren't misread as JSX
            if ch == "\n":
                out.append(self._advance())
                if group_depth == 0 and brace_depth == 0:
                    expect_expr = True
                continue

            # Backslash line continuation
            if ch == "\\" and self._peek(1) in ("\n", "\r"):
                out.append(self._advance())
                continue

            # Line comments
            if ch == "#":
                out.append(self._scan_comment())
                continue

            # Prefixed string literals: r"...", f"...", b"...", rf"""...""", etc.
            if ch.isalpha():
                pm = STRING_PREFIX_RE.match(self._src[self._pos :])
                if pm:
                    prefix = self._advance(len(pm.group(0)))
                    out.append(prefix)
                    out.append(self._scan_string(prefix.lower()))
                    expect_expr = False
                    continue

            # Unprefixed string literals
            if ch in ("'", '"'):
                out.append(self._scan_string(""))
                expect_expr = False
                continue

            # Inline JSX expression: `<Tag ...>` or `<>`
            if ch == "<" and expect_expr and self._is_jsx_start():
                start_line = self._line
                node = self._parse_jsx_node()
                end_line = self._line
                node_id = len(self._nodes)
                self._nodes.append(node)
                newlines = "\n" * max(0, end_line - start_line)
                out.append(f"(__lyn_jsx__({node_id}){newlines})")
                expect_expr = False
                continue

            # Numbers
            if ch.isdigit() or (ch == "." and self._peek(1).isdigit()):
                nm = NUMBER_RE.match(self._src[self._pos :])
                if nm:
                    out.append(self._advance(len(nm.group(0))))
                    expect_expr = False
                    continue

            # Identifiers and keywords
            if ch.isalpha() or ch == "_":
                im = IDENT_RE.match(self._src[self._pos :])
                ident = self._advance(len(im.group(0)))  # type: ignore[union-attr]
                out.append(ident)
                expect_expr = ident in EXPR_KEYWORDS
                continue

            # Braces
            if ch == "{":
                brace_depth += 1
                out.append(self._advance())
                expect_expr = True
                continue

            if ch == "}":
                if brace_depth > 0:
                    brace_depth -= 1
                out.append(self._advance())
                expect_expr = False
                continue

            # Parentheses and brackets
            if ch in ("(", "["):
                group_depth += 1
                out.append(self._advance())
                expect_expr = True
                continue

            if ch in (")", "]"):
                if group_depth > 0:
                    group_depth -= 1
                out.append(self._advance())
                expect_expr = False
                continue

            # Multi-char operators
            om = MULTI_OP_RE.match(self._src[self._pos :])
            if om:
                tok = self._advance(len(om.group(0)))
                out.append(tok)
                expect_expr = True
                continue

            # Single-char punctuation/operators
            tok = self._advance()
            out.append(tok)
            expect_expr = tok in SINGLE_EXPR_OPS

        return "".join(out)

    def _scan_comment(self) -> str:
        buf: list[str] = []
        while not self._eof() and self._peek() != "\n":
            buf.append(self._advance())
        return "".join(buf)

    def _scan_string(self, prefix: str) -> str:
        is_f = "f" in prefix
        quote_ch = self._peek()
        if self._slice(3) == quote_ch * 3:
            delim = quote_ch * 3
        else:
            delim = quote_ch

        buf: list[str] = [self._advance(len(delim))]
        dlen = len(delim)

        while not self._eof():
            ch = self._peek()

            if ch == "\\":
                buf.append(self._advance(min(2, self._len - self._pos)))
                continue

            if is_f and ch == "{":
                if self._peek(1) == "{":
                    buf.append(self._advance(2))
                    continue
                buf.append(self._advance())
                buf.append(self._scan_fstring_expr())
                if self._peek() == "}":
                    buf.append(self._advance())
                continue

            if is_f and ch == "}" and self._peek(1) == "}":
                buf.append(self._advance(2))
                continue

            if self._slice(dlen) == delim:
                buf.append(self._advance(dlen))
                break

            buf.append(self._advance())

        return "".join(buf)

    def _scan_fstring_expr(self) -> str:
        """Scans `{expr[!conv][:format_spec]}` inside an f-string."""
        buf: list[str] = []
        # Scan Python expression tokens until top-level `}` or format spec `:`
        brace_depth = 0
        group_depth = 0
        while not self._eof():
            ch = self._peek()
            if ch == "}" and brace_depth == 0 and group_depth == 0:
                break
            if ch == ":" and brace_depth == 0 and group_depth == 0 and self._peek(1) != "=":
                # Format specification: consume until matching `}` (handling nested `{width}`)
                buf.append(self._advance())
                while not self._eof():
                    fc = self._peek()
                    if fc == "}":
                        break
                    if fc == "{":
                        buf.append(self._advance())
                        buf.append(self._scan_python(stop_on_rbrace=True))
                        if self._peek() == "}":
                            buf.append(self._advance())
                        continue
                    buf.append(self._advance())
                break
            if ch in ("'", '"'):
                buf.append(self._scan_string(""))
                continue
            if ch.isalpha():
                pm = STRING_PREFIX_RE.match(self._src[self._pos :])
                if pm:
                    pref = self._advance(len(pm.group(0)))
                    buf.append(pref)
                    buf.append(self._scan_string(pref.lower()))
                    continue
            if ch == "{":
                brace_depth += 1
            elif ch == "}" and brace_depth > 0:
                brace_depth -= 1
            elif ch in ("(", "["):
                group_depth += 1
            elif ch in (")", "]") and group_depth > 0:
                group_depth -= 1
            buf.append(self._advance())
        return "".join(buf)

    def _is_jsx_start(self) -> bool:
        if self._peek() != "<":
            return False
        nxt = self._peek(1)
        if nxt == ">":
            return True
        if not nxt or not nxt.isalpha():
            return False
        return JSX_START_RE.match(self._src[self._pos :]) is not None

    def _parse_jsx_node(self) -> Any:
        start_line = self._line
        start_col = self._col
        self._advance()  # '<'

        # Fragment `<> ... </>`
        if self._peek() == ">":
            self._advance()
            children = self._parse_jsx_children(None, start_line, start_col)
            return FragmentNode(children=children, line=start_line, col=start_col)

        tag = self._parse_jsx_tag_name()
        attrs = self._parse_jsx_attrs()
        self._skip_ws()

        self_closing = False
        if self._peek() == "/" and self._peek(1) == ">":
            self._advance(2)
            self_closing = True
        elif self._peek() == ">":
            self._advance()
        else:
            self._error(f"Expected '>' or '/>' to close <{tag}>")

        is_component = tag[0].isupper()
        is_void = (not is_component) and (tag.lower() in VOID_TAGS)

        if self_closing or is_void:
            children = []
        else:
            children = self._parse_jsx_children(tag, start_line, start_col)

        if any(a.name == "html" for a in attrs) and children:
            self._error(f"<{tag} html={{...}}> cannot have children", line=start_line, col=start_col)

        if is_component:
            return ComponentNode(name=tag, attrs=attrs, children=children, line=start_line, col=start_col)
        return ElementNode(tag=tag, attrs=attrs, children=children, line=start_line, col=start_col)

    def _parse_jsx_tag_name(self) -> str:
        m = JSX_TAG_RE.match(self._src[self._pos :])
        if not m:
            self._error("Invalid JSX tag name")
        return self._advance(len(m.group(0)))  # type: ignore[union-attr]

    def _parse_jsx_attrs(self) -> list[AttrNode]:
        attrs: list[AttrNode] = []
        while True:
            self._skip_ws()
            if self._eof() or self._peek() == ">" or (self._peek() == "/" and self._peek(1) == ">"):
                break

            aline = self._line
            acol = self._col
            m = JSX_ATTR_RE.match(self._src[self._pos :])
            if not m:
                self._error(f"Unexpected token '{self._peek()}' in JSX attributes", line=aline, col=acol)
            name = self._advance(len(m.group(0)))  # type: ignore[union-attr]
            self._skip_ws()

            if self._peek() == "=":
                self._advance()
                self._skip_ws()
                if self._peek() in ('"', "'"):
                    quote = self._advance()
                    val_chars: list[str] = []
                    while not self._eof() and self._peek() != quote:
                        if self._peek() == "\\" and self._peek(1) == quote:
                            self._advance()
                            val_chars.append(self._advance())
                        else:
                            val_chars.append(self._advance())
                    if self._eof():
                        self._error(f"Unterminated attribute string for {name}", line=aline, col=acol)
                    self._advance()  # closing quote
                    attrs.append(AttrNode(name=name, kind="string", value="".join(val_chars), line=aline, col=acol))
                elif self._peek() == "{":
                    self._advance()
                    code_line = self._line
                    code = self._scan_python(stop_on_rbrace=True)
                    if self._peek() != "}":
                        self._error(f"Unterminated '{{' in attribute {name}", line=aline, col=acol)
                    self._advance()
                    attrs.append(AttrNode(name=name, kind="expr", value=code.strip(), line=aline, col=acol, code_line=code_line + _blank_lines(code)))
                else:
                    self._error(f"Attribute {name}= expects a string or {{expression}}")
            else:
                attrs.append(AttrNode(name=name, kind="bool", value=True, line=aline, col=acol))
        return attrs

    def _parse_jsx_children(self, open_tag: str | None, open_line: int, open_col: int) -> list[Any]:
        children: list[Any] = []
        while not self._eof():
            # Closing tag `</tag>` or `</>`
            if self._peek() == "<" and self._peek(1) == "/":
                cline = self._line
                ccol = self._col
                self._advance(2)
                if open_tag is None:
                    self._skip_ws()
                    if self._peek() != ">":
                        self._error(f"Expected '</>' to close fragment opened at line {open_line}", line=cline, col=ccol)
                    self._advance()
                    return self._normalize_text_children(children)
                close_name = self._parse_jsx_tag_name()
                self._skip_ws()
                if self._peek() != ">":
                    self._error(f"Expected '>' in closing tag </{close_name}>")
                self._advance()
                if close_name != open_tag:
                    self._error(
                        f"Mismatched closing tag </{close_name}>; expected </{open_tag}> (opened at line {open_line})",
                        line=cline,
                        col=ccol,
                    )
                return self._normalize_text_children(children)

            # HTML comment `<!-- ... -->`
            if self._slice(4) == "<!--":
                self._advance(4)
                while not self._eof() and self._slice(3) != "-->":
                    self._advance()
                if self._eof():
                    self._error("Unterminated HTML comment", line=open_line, col=open_col)
                self._advance(3)
                continue

            # Nested JSX element / fragment
            if self._peek() == "<":
                children.append(self._parse_jsx_node())
                continue

            # Python expression `{ ... }`, or a comment
            if self._peek() == "{":
                comment = JSX_COMMENT_RE.match(self._src, self._pos)
                if comment:
                    self._advance(len(comment.group()))
                    continue
                eline = self._line
                ecol = self._col
                self._advance()
                code = self._scan_python(stop_on_rbrace=True)
                if self._peek() != "}":
                    self._error("Unterminated '{' in JSX expression", line=eline, col=ecol)
                self._advance()
                stripped = code.strip()
                if stripped:
                    children.append(ExprNode(code=stripped, line=eline, col=ecol, code_line=eline + _blank_lines(code)))
                continue

            # Raw text until `<` or `{`
            tline = self._line
            tcol = self._col
            buf: list[str] = []
            while not self._eof() and self._peek() not in ("<", "{"):
                buf.append(self._advance())
            text = "".join(buf)
            if text:
                children.append(TextNode(text=text, line=tline, col=tcol))

        label = f"<{open_tag}>" if open_tag else "<>"
        self._error(f"Unclosed JSX tag {label} opened at line {open_line}", line=open_line, col=open_col)
        return []  # unreachable

    def _normalize_text_children(self, children: list[Any]) -> list[Any]:
        out: list[Any] = []
        total = len(children)
        for idx, child in enumerate(children):
            if not isinstance(child, TextNode):
                out.append(child)
                continue

            text = child.text
            if "\n" in text:
                lines = text.split("\n")
                cleaned_lines: list[str] = []
                for i, ln in enumerate(lines):
                    if i == 0:
                        part = ln.rstrip()
                    elif i == len(lines) - 1:
                        part = ln.lstrip()
                    else:
                        part = ln.strip()
                    if part:
                        cleaned_lines.append(part)
                cleaned = " ".join(cleaned_lines)
                lead_space = text.startswith((" ", "\t")) and idx > 0
                trail_space = text.endswith((" ", "\t")) and idx < total - 1
                if cleaned:
                    cleaned = f"{' ' if lead_space else ''}{cleaned}{' ' if trail_space else ''}"
                    out.append(TextNode(text=cleaned, line=child.line, col=child.col))
            elif text:
                out.append(child)
        return out

    def _skip_ws(self) -> None:
        while not self._eof() and self._peek() in (" ", "\t", "\r", "\n"):
            self._advance()
