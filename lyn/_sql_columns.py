"""Which column each `?` of a statement belongs to, so that Studio's profiler can hide the values that go to a password.

It reads the statement by its marks, not its grammar, and where it isn't sure it says so (ANY): then every text is hidden.
"""

from __future__ import annotations

import re

# "It could be any of the table's columns"
ANY = "*"
# Longer statements, and those with more brackets in one another, aren't read: a request must not wait for its profile
LONGEST = 200_000
DEEPEST = 500

_TOKEN_RE = re.compile(
    r"""(?P<skip>\s+|--[^\n]*|/\*.*?\*/|::\s*\w+)
    |(?P<text>'[^']*(?:''[^']*)*'|(?P<tag>\$\w*\$).*?(?P=tag))
    |(?P<name>"[^"]*(?:""[^"]*)*"|`[^`]*(?:``[^`]*)*`|\[[A-Za-z_][^\[\]?]*\])
    |(?P<literal>\?\?)|(?P<value>\?\d*|%s)
    |(?P<arrow>->>?)|(?P<op><=|>=|<>|!=|==|\|\||[=<>~])
    |(?P<word>\w+)|(?P<mark>.)""",
    re.DOTALL | re.VERBOSE,
)
_COMPARES = frozenset({"LIKE", "ILIKE", "IN", "BETWEEN", "IS", "REGEXP", "RLIKE", "GLOB", "MATCH", "SIMILAR"})
_STARTS_ANEW = frozenset(
    "AND OR WHERE SET ON WHEN THEN ELSE HAVING LIMIT OFFSET SELECT FROM RETURNING ORDER GROUP JOIN USING UNION DO UPDATE CASE END".split()
)
_BEFORE_A_NAME = frozenset({"AS", "COLLATE"})  # one that isn't a column's


class _Level:
    """What is known between one pair of parentheses: whose value comes next."""

    def __init__(self, column: str | None, slots: list[str] | None = None) -> None:
        self.around = column
        self.slots = slots
        self.slot = 0
        self.names: list[str | None] = [None]
        self.between = False
        self.column = self.in_slot()

    def in_slot(self) -> str | None:
        if self.slots is None:
            return self.around
        return self.slots[self.slot] if self.slot < len(self.slots) else ANY

    def anew(self) -> None:
        self.column, self.names[-1], self.between = self.in_slot(), None, False

    def comma(self) -> None:
        self.slot += 1
        self.names.append(None)
        self.anew()


def placeholder_columns(sql: str) -> list[str | None]:
    """The column of each positional placeholder, in order: the one it is compared with, or put into. None: none (a
    LIMIT); ANY: not known. An empty list when it wasn't read."""
    if len(sql) > LONGEST:
        return []
    tokens = [(m.lastgroup or "", m.group(0)) for m in _TOKEN_RE.finditer(sql) if m.lastgroup not in ("skip", "literal")]
    tokens = [("text", t) if k == "tag" else (k, t) for k, t in tokens]
    if any(k == "value" and t.startswith("?") for k, t in tokens):
        tokens = [(k, t) for k, t in tokens if t != "%s"]
    found: dict[int, str | None] = {}
    root = _Level(None)
    levels = [root]
    into: list[str] | None = None  # the columns an INSERT names
    tuple_columns: list[str] | None = None
    in_values = False
    i = 0
    while i < len(tokens):
        kind, text = tokens[i]
        upper = text.upper() if kind == "word" else ""
        here = levels[-1]
        i += 1
        if kind == "value":
            column = here.column
            if column is None and _kind(tokens, i) == "op" and _kind(tokens, i + 1) in ("word", "name"):
                column = _name(tokens[i + 1][1])  # ? = password
            number = int(text[1:]) - 1 if text[1:].isdigit() else len(found)
            found[number] = column if found.get(number) is None else found[number]
        elif text == "(" and kind == "mark":
            if len(levels) > DEEPEST:
                return []
            slots, tuple_columns = tuple_columns, None
            # Rows in rows aren't told apart: (a, b) IN ((?, ?), (?, ?)), INSERT INTO t (a, b) (VALUES (?, ?))
            rows = _text(tokens, i) == "(" if slots else into is not None and here is root and _text(tokens, i).upper() == "VALUES"
            if here is root and into is not None and (in_values or (here.column is None and _text(tokens, i).upper() in ("SELECT", "WITH"))):
                slots = into
            levels.append(_Level(ANY) if rows else _Level(here.column, slots))
        elif text == ")" and kind == "mark" and len(levels) > 1:
            closed = levels.pop()
            names = [n for n in closed.names if n]
            here = levels[-1]
            here.names[-1] = names[-1] if names else here.names[-1]  # lower(email) = ?
            if len(names) > 1 and _kind(tokens, i) in ("op", "word") and _text(tokens, i + 1) == "(":
                tuple_columns = names  # (a, b) = (?, ?)
        elif text == "," and kind == "mark":
            here.comma()
        elif kind == "op" or upper in _COMPARES:
            here.column = here.names[-1] or here.column
            here.between = upper == "BETWEEN"
        elif kind == "arrow":
            if _kind(tokens, i) == "text":
                here.names[-1] = tokens[i][1].strip("'")  # data->>'password' = ?
                i += 1
        elif upper in _BEFORE_A_NAME:
            i += 1
        elif upper in ("INSERT", "REPLACE") and here is root and _into(tokens, i) is not None:
            i, into = _into(tokens, i) or (i, [])
        elif upper == "VALUES" and here is root and into is not None:
            in_values = True
        elif upper == "AND" and here.between:
            here.between = False
        elif upper in _STARTS_ANEW:
            if here is root and into is not None:
                in_values = False
                here.slots, here.slot = (into, 0) if upper == "SELECT" else (None, 0)  # INSERT INTO t (a, b) SELECT ?, ?
            here.anew()
        elif kind in ("word", "name"):
            here.names[-1] = _name(text)
    return [found.get(n) for n in range(max(found, default=-1) + 1)]


def _kind(tokens: list[tuple[str, str]], i: int) -> str:
    return tokens[i][0] if i < len(tokens) else ""


def _text(tokens: list[tuple[str, str]], i: int) -> str:
    return tokens[i][1] if i < len(tokens) else ""


def _name(text: str) -> str:
    return text.strip('"`[]')


def _into(tokens: list[tuple[str, str]], i: int) -> tuple[int, list[str]] | None:
    """Where an INSERT goes on after its table and columns, and these columns: none when it doesn't name them. None when
    it isn't one (the function replace())."""
    while _text(tokens, i).upper() in ("OR", "REPLACE", "IGNORE", "ROLLBACK", "ABORT", "FAIL", "LOW_PRIORITY", "HIGH_PRIORITY", "DELAYED"):
        i += 1
    if _text(tokens, i).upper() != "INTO":
        return None
    i += 2  # the table
    while _text(tokens, i) == ".":
        i += 2
    if _text(tokens, i).upper() == "AS":
        i += 2
    if _text(tokens, i) != "(" or _text(tokens, i + 1).upper() in ("SELECT", "WITH", "VALUES"):
        return i, []
    names = []
    i += 1
    while i < len(tokens) and tokens[i][1] != ")":
        if tokens[i][0] in ("word", "name"):
            names.append(_name(tokens[i][1]))
        i += 1
    return i + 1, names
