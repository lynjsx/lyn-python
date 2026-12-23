"""Which columns the placeholders of a statement belong to: those a value is stored in or compared with. Studio's profiler
hides the values of the ones that hold secrets.

It reads the statement's words, not its grammar: a value belongs to every column of its expression, on both sides of the
`=` (`COALESCE(token, '') = ?`), and to all those of a comparison of several (`(token, id) = (?, ?)`). Where it can't
tell, it says so (UNKNOWN), and the value is treated as one that could be a secret.
"""

from __future__ import annotations

import re
from typing import NamedTuple, Union

from ._masking import is_secret_name

# Stands for a column whose name the statement doesn't tell, as in `INSERT INTO users VALUES (?, ?)`
UNKNOWN = "?"
# Longer statements, and those with more brackets in one another, aren't read: a request must not wait for its profile
LONGEST = 100_000
DEEPEST = 500
# A longer text isn't looked at for the name of a secret
_LONGEST_NAME = 200
# An expression with more columns than this has UNKNOWN for the rest
_MOST = 50

_TEXTS = (
    r"'[^']*(?:''[^']*)*'(?!')",
    r"'[^'\\]*(?:(?:\\.|'')[^'\\]*)*'(?!')",  # \' doesn't end this one
)
_TOKENS = [
    re.compile(
        r"""(?P<skip>\s+|--[^\n]*|/\*(?:[^*]|\*(?!/))*(?:\*/|\Z))
        |(?P<text>"""
        + text
        + r"""|\$(?P<tag>(?:[A-Za-z_]\w*)?)\$.*?\$(?P=tag)\$)
        |(?P<quoted>"[^"]*(?:""[^"]*)*"(?!")|`[^`]*(?:``[^`]*)*`(?!`)|\[[^\]?:',]{1,512}\])
        |(?P<open>['"`]|\$(?:[A-Za-z_]\w*)?\$)
        |(?P<word>[A-Za-z_\x80-\U0010ffff][\w$\#\x80-\U0010ffff]*)
        |(?P<named>(?<!:):[A-Za-z_]\w*|%\(\w+\)s)
        |(?P<mark>\?(?!\?)\d*)|(?P<driver>%s)
        |(?P<rest>\?\?|\d[\w.]*|::|.)""",
        re.DOTALL | re.VERBOSE | re.ASCII,
    )
    for text in _TEXTS
]

# Words that aren't columns. Those with a value begin another expression: "any" anywhere; "query" only as a part of a
# query, not in `EXTRACT(YEAR FROM token)`; "tables" as that, and what follows is where the rows come from
_WORDS = {
    **dict.fromkeys(
        "AND OR WHERE ON HAVING SELECT LIMIT OFFSET FETCH ORDER GROUP PARTITION RETURNING UNION INTERSECT EXCEPT MINUS UPDATE DELETE VALUES WHEN THEN ELSE".split(),
        "any",
    ),
    **dict.fromkeys(("SET", "WINDOW"), "query"),
    **dict.fromkeys(("FROM", "JOIN", "USING", "WITH"), "tables"),
    **dict.fromkeys(
        (
            "LIKE ILIKE IN BETWEEN IS REGEXP RLIKE GLOB MATCH SIMILAR NOT NULL ALL ANY SOME DISTINCT AS TO BINARY TRUE FALSE DEFAULT ESCAPE "
            "COLLATE BY FOR ASC DESC ARRAY ROW RECURSIVE END"
        ).split(),
        "",
    ),
}
_QUERIES = frozenset({"SELECT", "WITH", "UPDATE", "DELETE", "VALUES"})
_NEXT_SELECT = frozenset({"UNION", "INTERSECT", "EXCEPT", "MINUS"})
# The words between INSERT and the table
_BEFORE_TABLE = frozenset("OR REPLACE IGNORE ROLLBACK ABORT FAIL LOW_PRIORITY HIGH_PRIORITY DELAYED INTO".split())

# A column's name, or the place in `later` where it will be: (which rows, which value of a row)
_Name = Union[str, "tuple[int, int]"]
_Columns = Union["dict[int, str]", int, None]


class Placeholder(NamedTuple):
    name: str | None  # of `:token`; None for a `?`
    columns: list[str]


class _TooMany(Exception):
    pass


class _Bracket:
    """An open bracket (the statement itself is the first), and the expression that is read in it now."""

    __slots__ = (
        "at", "between", "fresh", "given", "gives", "into", "is_", "item", "kept", "list", "names", "number", "outer", "places", "query",
        "source", "tables",
    )  # fmt: skip

    def __init__(self, is_: str, number: int, outer: int | None, source: str | None, into: _Columns, columns: _Columns) -> None:
        self.is_ = is_  # what opened it: `(`, `[`, CASE, VALUES
        self.number = number
        self.outer = outer  # the expression it is a part of
        self.source = source  # when it is one of a query's tables: the word before them
        self.query = is_ == "" or columns is not None  # whether its commas end an expression
        self.given: dict[_Name, int] = {}  # the columns whose values it stands for
        self.into = into  # the columns that the SELECT in it is stored in
        self.list = columns  # those of a row's values (or their place in `later`), and which of them comes now
        self.item = 0
        # The expression that the WHENs of `CASE a WHEN …` are compared with
        self.kept: tuple[dict[_Name, int], list[int], int | None] | None = None
        # The expression that is read now
        self.names: dict[_Name, int] = {}
        self.places: list[int] = []
        self.at: int | None = None  # its number, if it has one
        self.between = False  # whether the next AND is BETWEEN's
        self.gives = is_ in ("(", "[")  # whether its columns are among `given`
        self.tables: str | None = None  # as `source`
        self.fresh = is_ == "("  # whether a SELECT can follow


class _Expression(NamedTuple):
    """One that holds a placeholder or a bracket."""

    names: dict[_Name, int]  # its columns, and which bracket in it they are from (0: none, they are its own; -1: several)
    outer: int | None  # the expression its bracket is a part of
    bracket: int  # that bracket's number
    sees_all: bool  # what it takes over from there: everything, or only the columns from other brackets


def placeholders(sql: str, positional: int | None = None) -> list[Placeholder]:
    """The columns of each placeholder, in order. `positional`: how many `?` have a value, if that is known; a statement
    that has another number of them was misread, or is wrong, and then nothing is said about any of them."""
    # Whether \' ends a text depends on the server (it doesn't in MySQL): where both can be, each says something
    readings = []
    for pattern in _TOKENS if "\\'" in sql else _TOKENS[:1]:
        try:
            found = _Reader().read(sql, pattern)
        except _TooMany:
            break
        if found is not None and (positional is None or positional == sum(p.name is None for p in found)):
            readings.append(found)
    if not readings:
        return [Placeholder(None, [UNKNOWN])] * (positional or 0)
    return readings[0] if len(readings) == 1 or readings[0] == readings[1] else _either(*readings)


def _either(one: list[Placeholder], other: list[Placeholder]) -> list[Placeholder]:
    """Two readings in one: the columns that a value has in either."""
    marks = [p.columns for p in other if p.name is None]
    both = [p for p in (*one, *other) if p.name is not None]
    for i, p in enumerate(p for p in one if p.name is None):
        both.append(Placeholder(None, list(dict.fromkeys(p.columns + (marks[i] if i < len(marks) else [UNKNOWN])))))
    return both


def _add(names: dict[_Name, int], name: _Name, bracket: int) -> None:
    if name not in names and len(names) >= _MOST:
        name = UNKNOWN
    names[name] = bracket if names.get(name, bracket) == bracket else -1


class _Reader:
    def __init__(self) -> None:
        # What each token is, what it says, and that in capitals (empty for a text and a name in quotes)
        self.types: list[str] = []
        self.texts: list[str] = []
        self.words: list[str] = []
        self.names: list[str | None] = []  # of each placeholder
        # Which value each `?` stands for, from 1: SQLite's `?2` is the second, a `?` the one after the highest
        self.numbers: dict[int, int] = {}
        self.highest = 0
        self.numbered = False
        self.places: dict[int, int] = {}  # the expression each placeholder is in
        self.expressions: list[_Expression | None] = []
        self.alike: dict[object, int] = {}  # the expressions that are alike: a statement may have 65,535 placeholders
        self.open: list[_Bracket] = []
        self.brackets = 0
        # Whether something is where it can't be: a bracket or CASE that ends without a beginning or the other way round, or
        # a query's word in a CASE
        self.broken = False
        # The columns that are told after the rows: `(VALUES (?, ?)) AS source (id, token)`
        self.later: list[dict[int, str]] = []
        self.aliases: dict[str, dict[_Name, int]] = {}  # the columns that another name stands for: `SELECT token AS t`

    def read(self, sql: str, pattern: re.Pattern[str]) -> list[Placeholder] | None:
        if len(sql) > LONGEST or not self.split(sql, pattern):
            return None
        self.push("")
        i, count = 0, len(self.types)
        while i < count:
            i = self.token(i) + 1
        if self.broken or len(self.open) > 1:
            return None
        self.end_of_expression()
        return self.result()

    def split(self, sql: str, pattern: re.Pattern[str]) -> bool:
        """The tokens of the statement. False: a text without an end is in it, or more brackets in one another than are read."""
        depth = 0
        for found in pattern.finditer(sql):
            kind, text = found.lastgroup or "", found.group()
            if kind == "tag":
                kind = "text"
            if kind == "skip":
                continue
            if kind == "open":
                return False
            if text in ("(", "["):
                depth += 1
                if depth > DEEPEST:
                    return False
            elif text in (")", "]"):
                depth -= 1
            quoted = kind == "quoted"
            self.types.append(kind)
            self.texts.append(_unquoted(text) if quoted else text)
            self.words.append("" if quoted or kind == "text" else text.upper())
        if "driver" in self.types:  # `%s` is the placeholder of some drivers, where the statement has no `?`
            self.types = [("rest" if "mark" in self.types else "mark") if kind == "driver" else kind for kind in self.types]
        return True

    def token(self, i: int) -> int:
        """Reads token `i` and returns the last one that was read with it."""
        kind, text = self.types[i], self.texts[i]
        top = self.open[-1]
        if kind in ("named", "mark"):
            place = len(self.names)
            top.places.append(place)
            if kind == "mark":
                number = int(text[1:7]) if text[1:].isdigit() else self.highest + 1
                self.numbers[place] = number
                self.numbered = self.numbered or text[1:].isdigit()
                self.highest = max(self.highest, number)
            self.names.append(re.sub(r"\W|s\Z" if text[0] == "%" else ":", "", text) if kind == "named" else None)
        elif kind in ("quoted", "word"):
            return self.word(i, text.upper(), kind == "quoted")
        elif kind == "text":
            # The key of a secret in JSON: data->>'token' = ?, json_set(data, '$.token', ?)
            if len(text) <= _LONGEST_NAME and is_secret_name(text):
                _add(top.names, text, 0)
        elif text in ("(", "["):
            self.push(text)
        elif text == ")" or (text == "]" and top.is_ == "["):
            self.broken = self.broken or len(self.open) == 1
            self.pop()
        elif text == "," and top.query:
            self.end_of_expression()
            top.item += 1
        elif text == ";":
            self.broken = self.broken or len(self.open) > 1
            self.clause("")
            top.into = None
        elif text == "*" and i > 0 and self.words[i - 1] in (".", ",", "SELECT", "DISTINCT", "ALL"):
            _add(top.names, UNKNOWN, 0)  # (SELECT * FROM t) = ?
            top.list = None if top.list is None else {}  # SELECT u.*, ?: how many columns come before it isn't known
        return i

    def word(self, i: int, word: str, quoted: bool) -> int:
        top = self.open[-1]
        does = None if quoted else _WORDS.get(word)
        if not quoted and word in ("INSERT", "REPLACE"):
            return self.insert(i)
        after, before = self.at(i + 1), self.at(i - 1)
        if does is not None and word == "VALUES" and after in ("(", "ROW"):
            return self.values(i)
        if not quoted and word == "CASE":
            self.push("CASE")
            # CASE a WHEN …: what a is compared with is one expression with it
            self.open[-1].kept = None if after == "WHEN" else ({}, [], None)
        elif not quoted and word == "END" and top.is_ == "CASE":
            self.pop()
        elif not does:
            top.between = top.between or (does is not None and word == "BETWEEN")
            if word == "TABLE" and not quoted and before == "(":
                _add(top.names, UNKNOWN, 0)  # (TABLE t) = ?
            # (a name before a bracket is a function's, one before a dot a table's, one after :: a type's)
            if does is None and after not in ("(", ".") and before != "::":
                if top.query and top.tables is None and top.names and before == "AS":
                    known = self.aliases.setdefault(word, {})
                    for name in top.names:
                        _add(known, name, 0)
                _add(top.names, self.texts[i], 0)
                top.fresh = False
            elif does is None and after == "(" and is_secret_name(self.texts[i]):
                _add(top.names, self.texts[i], 0)  # set_password(?, ?)
        elif word == "AND" and top.between:
            top.between = False  # BETWEEN ? AND ?
        elif top.is_ == "CASE" and word in ("WHEN", "THEN", "ELSE"):
            self.when(word)
        elif word in ("AND", "OR"):
            self.end_of_expression()
        elif word == "WITH" and not top.fresh and (top.names or top.places):
            pass  # TIMESTAMP WITH TIME ZONE
        elif (does == "any" or top.query or (word == "WITH" and top.fresh)) and not (word in ("FROM", "ON") and before == "DISTINCT"):
            self.clause(word)
        return i

    def clause(self, word: str) -> None:
        """What begins with one of a query's words."""
        self.end_of_expression()
        top = self.open[-1]
        self.broken = self.broken or top.is_ == "CASE"
        top.query = top.query or word in _QUERIES
        top.gives = word in ("SELECT", "VALUES") or not top.query
        top.list = top.into if word == "SELECT" else None
        top.item = 0
        top.tables = word if _WORDS.get(word) == "tables" else None
        top.fresh = word in _NEXT_SELECT

    def when(self, word: str) -> None:
        """CASE [a] WHEN … THEN … ELSE …: its value is one after THEN or ELSE, the others are only looked at."""
        top = self.open[-1]
        kept = top.kept
        if kept is None:
            self.end_of_expression()
        elif word == "WHEN" and kept != ({}, [], None):
            self.end_of_expression()
            top.names, top.places, top.at = kept
            top.kept = ({}, [], None)
        elif word != "WHEN" and not top.gives:
            top.kept = (top.names, top.places, top.at)
            top.names, top.places, top.at = {}, [], None
        elif word != "WHEN":
            self.end_of_expression()
        top.gives = word != "WHEN"

    def push(self, is_: str, columns: _Columns = None) -> None:
        if len(self.open) > DEEPEST:
            raise _TooMany
        outer = source = into = None
        if self.open:
            top = self.open[-1]
            if top.at is None:
                self.expressions.append(None)
                top.at = len(self.expressions) - 1
            outer = top.at
            source = top.tables or (None if top.query and columns is None else top.source)
            into = top.into if is_ == "(" and top.fresh else None
        self.brackets += 1
        self.open.append(_Bracket(is_, self.brackets, outer, source, into, columns))

    def pop(self) -> None:
        if len(self.open) == 1:
            return
        self.end_of_expression()
        closed = self.open[-1]
        if closed.kept is not None and closed.kept != ({}, [], None):
            closed.names, closed.places, closed.at = closed.kept
            closed.gives = False
            self.end_of_expression()
        self.open.pop()
        top = self.open[-1]
        for name in closed.given:  # LOWER(token) = ?
            _add(top.names, name, closed.number)
        top.fresh = False

    def end_of_expression(self) -> None:
        top = self.open[-1]
        if top.gives:
            for name in top.names:
                _add(top.given, name, 0)
        if top.places or top.at is not None:
            names = dict(top.names)
            if top.tables is not None and top.at is not None:
                names[UNKNOWN] = 0  # FROM unnest(?, ?) AS new (id, t)
            # A value of a query that is one of the tables of another: where that puts it isn't followed. MERGE's USING
            # calls its values what the table does
            value = top.source is not None and top.query and (top.list is not None or top.gives)
            if value and (top.source != "USING" or (not names and top.list is None)):
                names = {UNKNOWN: 0, **names}
            if top.list is not None:
                own: _Name = (top.list, top.item) if isinstance(top.list, int) else top.list.get(top.item, UNKNOWN)
                names = {own: 0, **names}
            outer = None if top.source is not None and top.query and not value else top.outer
            bracket = 0 if not top.given and top.is_ != "CASE" else top.number
            expression = _Expression(names, outer, bracket, not value)
            if top.at is not None:
                self.expressions[top.at] = expression
            else:
                key = (outer, bracket, value, tuple(names))
                top.at = self.alike.get(key)
                if top.at is None:
                    self.expressions.append(expression)
                    top.at = self.alike[key] = len(self.expressions) - 1
            for place in top.places:
                self.places[place] = top.at
        top.names, top.places, top.at = {}, [], None
        top.between = top.fresh = False

    def result(self) -> list[Placeholder]:
        around: list[dict[_Name, int]] = []
        columns: list[list[str]] = []
        alike: dict[object, dict[_Name, int]] = {}
        for found in self.expressions:
            assert found is not None
            if found.outer is None:
                around.append({})
            else:  # (what a bracket is in has a lower number, so it is known by now)
                outer = self.expressions[found.outer]
                assert outer is not None
                bracket = found.bracket if found.bracket in outer.names.values() else 0
                key = (found.outer, bracket, found.sees_all)
                if key not in alike:
                    alike[key] = _around(around[found.outer], outer.names, bracket, found.sees_all)
                around.append(alike[key])
            columns.append(self.told([*around[-1], *(n for n in found.names if n not in around[-1])]))
        if self.numbered:
            return self.by_number(columns)
        return [Placeholder(name, columns[self.places[place]]) for place, name in enumerate(self.names)]

    def by_number(self, columns: list[list[str]]) -> list[Placeholder]:
        """The same with SQLite's numbers: the named ones first, then one for each number, which can stand in several places."""
        if self.highest > LONGEST:
            raise _TooMany
        out = []
        numbered: list[dict[str, None]] = [{} for _ in range(self.highest)]
        for place, name in enumerate(self.names):
            if name is not None:
                out.append(Placeholder(name, columns[self.places[place]]))
            elif self.numbers[place] > 0:  # (a number may stand in thousands of places)
                numbered[self.numbers[place] - 1].update(dict.fromkeys(columns[self.places[place]]))
        used = set(self.numbers.values())
        return out + [Placeholder(None, list(all_) if n in used else [UNKNOWN]) for n, all_ in enumerate(numbered, 1)]

    def told(self, names: list[_Name]) -> list[str]:
        """The names as texts, and those that came after the rows in their place."""
        told: dict[_Name, int] = {}
        for name in names:
            told[name if isinstance(name, str) else self.later[name[0]].get(name[1], UNKNOWN)] = 0
        if self.aliases:
            todo = list(told)
            for name in todo:  # (which grows as another name stands for others)
                if UNKNOWN in told and len(told) >= _MOST:
                    break  # (full: any more would say the same)
                for other in self.aliases.get(str(name).upper(), ()):
                    if other not in told:
                        before = len(told)
                        _add(told, other, 0)
                        todo += list(told)[before:]
        return [str(name) for name in told]

    def insert(self, at: int) -> int:
        """INSERT [OR …|IGNORE] INTO table [AS alias] [(columns)], then VALUES (…), (…), or SELECT …, or SET column = …"""
        i = at + 1
        if self.at(i) == "(":
            # Either MERGE's INSERT (columns) VALUES (…), or the function INSERT(…) or REPLACE(…)
            columns, i = self.list_of_names(i) or ({}, i)
            return self.rows(i + 1, columns) if self.at(i) == "VALUES" else at
        while self.at(i) in _BEFORE_TABLE:
            i += 1
        i += 1
        while self.at(i) == ".":  # schema.table
            i += 2
        i += 2 if self.at(i) == "AS" else 0
        columns, i = self.list_of_names(i) or ({}, i)
        top = self.open[-1]
        top.query = True
        top.source = top.outer = None  # (WITH x AS (INSERT …): the values are stored, whatever x is used for)
        # What may come first: OUTPUT (SQL Server), OVERRIDING … VALUE (PostgreSQL)
        while i < len(self.types) and self.at(i) not in ("VALUES", "SELECT", "SET", "WITH", "(") and self.at(i + 1) != "(":
            i += 1
        if self.at(i) in ("VALUES", "VALUE"):  # (MySQL has both)
            return self.rows(i + 1, columns)
        self.clause("")
        top.fresh = True
        top.into = columns
        return i - 1

    def rows(self, i: int, columns: dict[int, str] | int) -> int:
        """Rows of values from token `i` on: `columns` are theirs, or the place in `later` where these will be. Returns the
        last token."""
        self.clause("VALUES")
        depth = len(self.open)
        while True:
            i += 1 if self.at(i) == "ROW" else 0
            if self.at(i) != "(":
                return i - 1
            self.push("VALUES", columns)
            i += 1
            while i < len(self.types) and not (self.at(i) == ")" and len(self.open) == depth + 1):
                i = self.token(i) + 1
            self.broken = self.broken or i >= len(self.types)
            self.pop()
            if self.at(i + 1) != ",":
                return i
            i += 2

    def values(self, i: int) -> int:
        """VALUES that aren't an INSERT's: `(VALUES (?, ?)) AS source (id, token)`, and MySQL's VALUES(column)."""
        if self.at(i + 3) == ")" and self.types[i + 2] not in ("mark", "named"):
            return i
        into = self.open[-1].into
        if into is not None:
            return self.rows(i + 1, into)
        number = len(self.later)
        self.later.append({})
        end = self.rows(i + 1, number)
        at = end + 1
        if self.at(at) == ")":
            found = self.list_of_names(at + (3 if self.at(at + 1) == "AS" else 2))
            if found is not None:
                self.later[number], after = found
                self.pop()
                return after - 1
        return end

    def list_of_names(self, i: int) -> tuple[dict[int, str], int] | None:
        """The names in the bracket at `i`, and what comes after it; None when it isn't a list of names."""
        if self.at(i) != "(":
            return None
        names: dict[int, str] = {}
        item = 0
        i += 1
        while i < len(self.types) and self.at(i) != ")":
            if self.types[i] in ("word", "quoted") and item not in names:
                names[item] = self.texts[i]
            elif self.at(i) == ",":
                item += 1
            else:
                return None
            i += 1
        return names, i + 1

    def at(self, i: int) -> str:
        """The word or sign of token `i` in capitals; "" for one in quotes, and where there is none."""
        return self.words[i] if 0 <= i < len(self.words) else ""


def _around(around: dict[_Name, int], names: dict[_Name, int], bracket: int, sees_all: bool) -> dict[_Name, int]:
    """The columns that an expression has from those around it: without what they have from its own bracket. In
    `(a = ? OR token = ?)` the first value isn't the token."""
    out = dict(around)
    for name, source in names.items():
        if (bracket == 0 or source != bracket) and (sees_all or source != 0):
            _add(out, name, 0)
    return out


def _unquoted(name: str) -> str:
    quote = name[0]
    return name[1:-1] if quote == "[" else name[1:-1].replace(quote * 2, quote)
