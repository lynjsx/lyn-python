"""What `lynpy new`, `make:crud` and the other `make:` commands write.

`make:crud Task` writes a page that lists, searches, sorts, pages, creates, edits and deletes the rows of a table, behind
sign-in. Every name that goes into the code is checked to be a plain identifier, and labels are written as string
literals, so neither a table nor a `--fields` list can put code in the page.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ._sources import EXTENSIONS, stem, target
from ._sources import extension as source_extension
from .errors import LynError
from .model import plural, singular, snake

if TYPE_CHECKING:
    from .db import Connection

TYPES = ("string", "text", "integer", "float", "boolean", "email", "date", "datetime", "enum")
_ALIASES = {"str": "string", "int": "integer", "bool": "boolean", "number": "float", "decimal": "float"}
_NAME_RE = re.compile(r"[a-z_][a-z0-9_]*")
AUTOMATIC = ("id", "created_at", "updated_at", "deleted_at")
# Left out of a page made from a table: secrets, and what decides who may do what. --fields can name them.
SENSITIVE_RE = re.compile(
    r"password|passwd|secret|token|api_?key|salt|otp|^roles?$|^is_(?:admin|staff|superuser)$|^admin$|permissions?$"
)
PRESETS = ("minimal", "api", "saas")


class ScaffoldError(LynError):
    """A page that can't be made: a wrong name, type or option."""


@dataclass
class Field:
    name: str
    type: str = "string"
    required: bool = True
    options: list[str] = field(default_factory=list)

    @property
    def label(self) -> str:
        return " ".join(p.capitalize() for p in self.name.split("_") if p)


@dataclass
class Crud:
    """The names of a CRUD page. `table`: a table that is there already and keeps its name; else the model's plural."""

    model: str
    fields: list[Field] = field(default_factory=list)
    table: str = ""
    needed: list[str] = field(default_factory=list)  # columns the page leaves out, which a new row has to have

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[A-Z][A-Za-z0-9]*", self.model):
            raise ScaffoldError(f"Model name '{self.model}' must be CamelCase letters and digits, e.g. Task or BlogPost")
        self.name = snake(self.model)
        self.table = self.table or _table_name(self.name)
        words = snake(self.table).strip("_")
        self.component = "".join(p.capitalize() for p in words.split("_"))
        self.title = words.replace("_", " ").capitalize()
        self.functions = (f"list_{words}", f"save_{self.name}", f"delete_{self.name}")
        self.file = words
        self.route = "/" + words.replace("_", "-")


def parse_fields(spec: str) -> list[Field]:
    """`title:string,price:float:nullable,status:enum(open|closed)`"""
    out: list[Field] = []
    for part in (p.strip() for p in spec.split(",")):
        if not part:
            continue
        name, kind, flag, *extra = [*(p.strip() for p in part.split(":")), "", ""]
        if any(extra):
            raise ScaffoldError(f"Field '{part}' has too many parts: name:type or name:type:nullable")
        if not _NAME_RE.fullmatch(name):
            raise ScaffoldError(f"Field name '{name}' must be lowercase letters, digits and _")
        if name in AUTOMATIC:
            raise ScaffoldError(f"'{name}' is set by itself: leave it out")
        if flag not in ("", "nullable"):
            raise ScaffoldError(f"Unknown option '{flag}' of {name}: only nullable")
        options: list[str] = []
        listed = re.fullmatch(r"enum\((.*)\)", kind)
        if listed:
            kind, options = "enum", [o.strip() for o in listed.group(1).split("|")]
            if not all(re.fullmatch(r"[\w .-]+", o) for o in options):
                raise ScaffoldError("enum options are letters, digits, spaces, _ . and -: status:enum(open|closed)")
        kind = _ALIASES.get(kind, kind or "string")
        if kind not in TYPES:
            raise ScaffoldError(f"Unknown type '{kind}' of {name}: {', '.join(TYPES)}")
        if kind == "enum" and not options:
            raise ScaffoldError(f"{name} needs its options: {name}:enum(open|closed)")
        if any(f.name == name for f in out):
            raise ScaffoldError(f"Field {name} is listed twice")
        out.append(Field(name, kind, not flag and kind != "boolean", options))
    return out


def read_fields(conn: Connection, table: str) -> tuple[list[Field], list[str], list[str]]:
    """The fields of a table's columns, the names of those left out, and of these the ones a new row can't do without."""
    if conn.dialect == "sqlite" and conn.native is None:
        required = {
            r["name"] for r in conn.query(f"PRAGMA table_info({conn.quote_ident(table)})") if r["notnull"] and r["dflt_value"] is None
        }
    else:
        schema = "current_schema()" if conn.dialect == "postgres" else "database()"
        required = {
            r["name"]
            for r in conn.query(
                "SELECT column_name AS name FROM information_schema.columns "
                f"WHERE table_schema = {schema} AND table_name = ? AND is_nullable = 'NO' AND column_default IS NULL",
                (table,),
            )
        }
    kept: list[Field] = []
    left: list[str] = []
    for col in conn.columns(table):
        name = col["name"]
        if name in AUTOMATIC:
            continue
        if SENSITIVE_RE.search(name.lower()) or not _NAME_RE.fullmatch(name):
            left.append(name)
            continue
        kind = _type_of(col["type"].lower(), name)
        kept.append(Field(name, kind, name in required and kind != "boolean"))
    return kept, left, [name for name in left if name in required]


def _type_of(sql: str, name: str) -> str:
    for pattern, kind in (
        (r"bool|tinyint", "boolean"),
        (r"int|serial", "integer"),
        (r"real|floa|doub|dec|numeric", "float"),
        (r"datetime|timestamp", "datetime"),
        (r"date", "date"),
    ):
        if re.search(pattern, sql):
            return kind
    if re.search(r"text|clob", sql) and re.search(r"desc|note|body|content|bio|summary|comment|message|detail", name):
        return "text"
    return "email" if name == "email" else "string"


def migration(table: str | None, fields: list[Field] | None = None) -> str:
    """A Python migration that makes `table`, or an empty one."""
    if table is None:
        return (
            "def up(schema, db):\n"
            '    pass  # schema.table("posts", lambda t: t.string("color").nullable())\n\n\n'
            "def down(schema, db):\n"
            '    pass  # schema.table("posts", lambda t: t.drop_column("color"))\n'
        )
    lines = []
    for f in fields or []:
        line = f't.{ {"email": "string", "enum": "string"}.get(f.type, f.type) }("{f.name}")'
        lines.append(line + (".default(False)" if f.type == "boolean" else "" if f.required else ".nullable()"))
    body = "".join(f"        {line}\n" for line in ["t.id()", *lines, "t.timestamps()"])
    return (
        f"def up(schema, db):\n    def {table}(t):\n{body}\n    schema.create(\"{table}\", {table})\n\n\n"
        f"def down(schema, db):\n    schema.drop(\"{table}\")\n"
    )


def sql_migration(table: str | None) -> str:
    if table is None:
        return "-- SQL that makes the change\n\n-- down\n-- SQL that undoes it\n"
    return (
        f"CREATE TABLE {table} (\n  id INTEGER PRIMARY KEY AUTOINCREMENT,\n"
        f"  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP\n);\n-- down\nDROP TABLE {table};\n"
    )


def _lit(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _rule(f: Field) -> str:
    rules = ["required"] if f.required else []  # an empty value is None, which every other rule lets pass
    rules += {
        "integer": ["integer"], "float": ["numeric"], "email": ["string", "email", "max:255"], "string": ["string", "max:255"],
        "text": ["string", "max:20000"], "date": ["string", "max:40"], "datetime": ["string", "max:40"],
        "enum": ["in:" + ",".join(f.options)],
    }.get(f.type, [])
    return "|".join(rules)


def _stored(f: Field) -> str:
    """How the checked value is written to the table."""
    key = _lit(f.name)
    if f.type == "boolean":
        return f'clean.get({key}) in (True, 1, "1", "true")'
    if f.type in ("integer", "float"):
        to = "int" if f.type == "integer" else "number"
        return f"{to}(clean[{key}])" if f.required else f"None if clean.get({key}) is None else {to}(clean[{key}])"
    return f"clean[{key}]" if f.required else f"clean.get({key})"


def _input(f: Field) -> str:
    key = _lit(f.name)

    def on(event: str, value: str) -> str:
        return f"on{event}={{lambda e: (draft := {{**draft, {key}: {value}}})}}"

    value = f"value={{draft[{key}]}}"
    if f.type == "boolean":
        control = f'<input type="checkbox" name={key} checked={{bool(draft[{key}])}} {on("Change", "e.target.checked")} />'
    elif f.type == "text":
        control = f'<textarea name={key} rows="4" {value} {on("Input", "e.target.value")}></textarea>'
    elif f.type == "enum":
        options = "".join(f"<option value={_lit(o)}>{o}</option>" for o in f.options)
        empty = "" if f.required else '<option value="">-</option>'
        control = f'<select name={key} {value} {on("Change", "e.target.value")}>{empty}{options}</select>'
    else:
        kinds = {"integer": "number", "float": "number", "email": "email", "date": "date", "datetime": "datetime-local"}
        step = ' step="any"' if f.type == "float" else ""
        control = f'<input type="{kinds.get(f.type, "text")}"{step} name={key} {value} {on("Input", "e.target.value")} />'
    return f"                    <label>{f.label}{' *' if f.required else ''} {control}</label>"


def _header(f: Field) -> str:
    key = _lit(f.name)
    return (
        f'                        <th><button class="sort" onClick={{lambda: sort_by({key})}}>{f.label}'
        f'{{arrow if sort == {key} else ""}}</button></th>'
    )


def _cell(f: Field) -> str:
    value = f"row[{_lit(f.name)}]"
    shown = f'"Yes" if {value} else "No"' if f.type == "boolean" else f'"" if {value} is None else {value}'
    return f"                            <td>{{{shown}}}</td>"


VIRTUAL_ROWS = 10_000
_ROW_PX = 40


def crud_page(crud: Crud, guard: str, *, virtual: bool = False) -> str:
    """The page's code. `guard` is the line above each function: `@auth`, `@auth("ability")` or nothing.

    `virtual`: one scrolling list of up to VIRTUAL_ROWS rows, of which only those in view are in the page, instead
    of pages of 15."""
    text = [f for f in crud.fields if f.type in ("string", "text", "email", "enum")]
    search = ""
    if text:
        tests = [f'.{"or_where" if i else "where"}({_lit(f.name)}, "LIKE", like)' for i, f in enumerate(text)]
        search = (
            '    if str(search).strip():\n        like = f"%{str(search).strip()}%"\n'
            f"        rows = rows.where(lambda q: q{''.join(tests)})\n"
        )
    empty = {"boolean": lambda f: "False", "enum": lambda f: _lit(f.options[0] if f.required else "")}
    subs = {
        "TITLE": crud.title, "TABLE": crud.table, "MODEL": crud.model, "NOUN": crud.name.replace("_", " "),
        "COMPONENT": crud.component, "LIST": crud.functions[0], "SAVE": crud.functions[1], "DELETE": crud.functions[2],
        "GUARD": guard + "\n" if guard else "",
        "COLUMNS": ", ".join(['"id"', *(_lit(f.name) for f in crud.fields)]),
        "SEARCH": search,
        "SEARCH_BOX": '\n                <input type="search" placeholder="Search" value={search} onInput={find} />' if text else "",
        "RULES": "".join(f"        {_lit(f.name)}: {_lit(_rule(f))},\n" for f in crud.fields),
        "NEEDED": (
            "    # The table wants these in a new row too, and the page leaves them out. Fill them in here: "
            + ", ".join(re.sub(r"[^\w .-]+", "?", name) for name in crud.needed) + "\n"
        ) if crud.needed else "",
        "ROW": "".join(f"        {_lit(f.name)}: {_stored(f)},\n" for f in crud.fields),
        "LABELS": ", ".join(f"{_lit(f.name)}: {_lit(f.label)}" for f in crud.fields),
        "BLANK": ", ".join(f"{_lit(f.name)}: {empty.get(f.type, lambda f: _lit(''))(f)}" for f in crud.fields),
        "INPUTS": "\n".join(map(_input, crud.fields)),
        "HEADERS": "\n".join(map(_header, crud.fields)),
        "NUMBER": _NUMBER if any(f.type == "float" for f in crud.fields) else "",
        "CELLS": "\n".join(map(_cell, crud.fields)),
        "SPAN": str(len(crud.fields) + 1),
    }
    code = re.sub(r"__([A-Z_]+?)__", lambda m: subs[m.group(1)], _CRUD)
    return _virtual(code, crud) if virtual else code


def _virtual(code: str, crud: Crud) -> str:
    """The CRUD page with its table as a virtual list: every row (up to VIRTUAL_ROWS) is loaded, and only the rows
    in view (and a few around them) are in the page, as with the UI kit's VirtualList."""
    swaps = [
        ("    per_page = 15\n", f"    per_page = {VIRTUAL_ROWS}  # one scrolling list: only the rows in view are in the page\n"),
        (
            "    confirming = state(None)  # the row whose Delete was clicked once\n",
            "    confirming = state(None)  # the row whose Delete was clicked once\n"
            "    top = state(0)  # the first row in view\n",
        ),
        (
            '    arrow = " \\u25B2" if direction == "asc" else " \\u25BC"\n',
            '    arrow = " \\u25B2" if direction == "asc" else " \\u25BC"\n'
            "    first = max(0, top - 6)\n    in_view = found[\"items\"][first:top + 18]\n",
        ),
        (
            "    def load(page):\n",
            f"    def on_scroll(e):\n        top = int(e.target.scrollTop // {_ROW_PX})\n\n    def load(page):\n",
        ),
        (
            "            <table>\n",
            '            <div class="window" onScroll={on_scroll}>\n'
            f'            <div style={{f"height:{{len(found[\'items\']) * {_ROW_PX} + {_ROW_PX}}}px;position:relative"}}>\n'
            f'            <table style={{f"position:absolute;top:{{first * {_ROW_PX}}}px;left:0"}}>\n',
        ),
        ("            </table>\n", "            </table>\n            </div>\n            </div>\n"),
        ('                        for row in found["items"]\n', "                        for row in in_view\n"),
        (
            '                <span>{found["total"]} in all, page {found["page"]} of {found["pages"]}</span>\n'
            '                <button disabled={found["page"] <= 1} onClick={lambda: load(found["page"] - 1)}>Previous</button>\n'
            '                <button disabled={found["page"] >= found["pages"]} onClick={lambda: load(found["page"] + 1)}>Next</button>\n',
            f'                <span>{{found["total"]}} in all{{" (the first {VIRTUAL_ROWS:,})" if found["total"] > {VIRTUAL_ROWS} else ""}}</span>\n',
        ),
        (
            '.crud footer { display: flex; gap: 10px; align-items: center; margin-top: 12px }\n',
            '.crud footer { display: flex; gap: 10px; align-items: center; margin-top: 12px }\n'
            f'.crud .window {{ height: 480px; overflow-y: auto; border: 1px solid #e2e8f0; border-radius: 8px }}\n'
            f'.crud .window tr {{ height: {_ROW_PX}px }}\n'
            '.crud .window td { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 320px }\n',
        ),
    ]
    for old, new in swaps:
        if old not in code:
            raise ScaffoldError("The virtual list could not be made from the CRUD page")  # (a changed template)
        code = code.replace(old, new, 1)
    return code.replace(f"`lynpy make:crud {crud.model}`", f"`lynpy make:crud {crud.model} --virtual`", 1)


_NUMBER = """def number(value):
    \"\"\"A number as the table keeps it: a whole one with all its digits, which a float past 2^53 hasn't.\"\"\"
    text = str(value).strip()
    return int(text) if text.lstrip("+-").isdecimal() else float(text)


"""

_CRUD = '''"""__TITLE__: list, create, edit and delete the rows of the __TABLE__ table.
Written by `lynpy make:crud __MODEL__`. It is your file now: change it as you like."""

STYLE = """
.crud { max-width: 1040px; margin: 24px auto; padding: 20px; background: #fff; color: #0f172a; border: 1px solid #e2e8f0; border-radius: 10px; font: 14px/1.5 system-ui, sans-serif }
.crud header { display: flex; gap: 10px; align-items: center; background: none; border: 0; padding: 0; margin-bottom: 14px }
.crud h1 { margin: 0 auto 0 0; font-size: 20px }
.crud table { width: 100%; border-collapse: collapse }
.crud th, .crud td { padding: 8px 10px; text-align: left; border-bottom: 1px solid #e2e8f0 }
.crud button { font: inherit; padding: 6px 12px; border: 1px solid #cbd5e1; border-radius: 6px; background: #fff; color: #0f172a; cursor: pointer }
.crud button.main { background: #059669; border-color: #059669; color: #fff }
.crud button.sort { border: 0; padding: 0; background: none; font-weight: 600 }
.crud input, .crud select, .crud textarea { font: inherit; padding: 6px 8px; border: 1px solid #cbd5e1; border-radius: 6px; background: #fff; color: #0f172a }
.crud form { display: grid; gap: 10px; padding: 14px; margin-bottom: 14px; background: #f8fafc; border-radius: 8px }
.crud label { display: grid; gap: 4px; justify-items: start }
.crud .problem { color: #b91c1c; margin: 0 }
.crud footer { display: flex; gap: 10px; align-items: center; margin-top: 12px }
"""


def exact(value):
    """A value for the browser: whole numbers that JavaScript would round (past 2^53) go as text."""
    return str(value) if isinstance(value, int) and abs(value) > 9007199254740991 else value


__NUMBER__# Server function: one page of rows. Its arguments come from the browser, so `sort` is checked against the columns.
__GUARD__def __LIST__(search: str = "", sort: str = "id", direction: str = "desc", page: int = 1):
    per_page = 15
    rows = Db.table("__TABLE__")
    # Only someone's own rows? rows = rows.where("user_id", Auth.user()["id"]), and the same in the functions below
__SEARCH__    total = rows.count()
    pages = max(1, (total + per_page - 1) // per_page)
    page = min(max(1, page), pages)
    columns = [__COLUMNS__]
    rows = rows.select(columns).order_by(sort if sort in columns else "id", "asc" if direction == "asc" else "desc")
    items = [{key: exact(value) for key, value in row.items()} for row in rows.limit(per_page).offset((page - 1) * per_page).get()]
    return {"items": items, "total": total, "page": page, "pages": pages}


# Server function: checks the form, then inserts a row (id None) or updates one. Only the columns named here are written.
__GUARD__@rate_limit(max=60, per=60)
def __SAVE__(id: int | None, values: dict):
    clean = validate({key: None if value == "" else value for key, value in values.items()}, {
__RULES__    })
    row = {
__ROW__    }
    if id is not None:
        changed = Db.table("__TABLE__").where("id", id).update(row)
        if Db.table("__TABLE__").where("id", id).first() is None:
            raise RpcError(f"Not saved: there is no #{id} any more", 409)
        if not changed and Db.connection().dialect != "mysql":  # (MySQL can count a row that held these values as unchanged)
            raise RpcError(f"Not saved: the database left #{id} as it was", 409)
        return exact(id)
__NEEDED__    added = Db.table("__TABLE__").insert(row)
    if not added:
        raise RpcError("Not saved: the database didn't take the new row", 409)
    return exact(added)


__GUARD__@rate_limit(max=60, per=60)
def __DELETE__(id: int):
    if not Db.table("__TABLE__").where("id", id).delete():
        raise RpcError(f"Not deleted: there is no #{id} any more, or the database keeps it", 409)
    return True


__GUARD__def __COMPONENT__():
    Page.title("__TITLE__")
    found = state(__LIST__())
    search = state("")
    sort = state("id")
    direction = state("desc")
    draft = state(None)  # the form's values, None while it is closed
    editing = state(None)  # the id of the row being edited, None for a new one
    problems = state([])
    confirming = state(None)  # the row whose Delete was clicked once

    arrow = " \\u25B2" if direction == "asc" else " \\u25BC"

    def load(page):
        found = __LIST__(search, sort, direction, page)

    def find(e):
        search = e.target.value
        load(1)

    def sort_by(column):
        direction = "desc" if sort == column and direction == "asc" else "asc"
        sort = column
        load(1)

    def open_form(row):
        blank = {__BLANK__}
        editing = row["id"] if row else None
        problems = []
        draft = {key: value if row is None or row[key] is None else row[key] for key, value in blank.items()}

    def save(e):
        e.preventDefault()
        problems = []
        labels = {__LABELS__}
        try:
            __SAVE__(editing, draft)
            draft = None
            load(found["page"])
        except RpcError as ex:
            errors = ex.data["errors"] if ex.status == 422 and ex.data else {}
            problems = [f"{labels[key]} {', '.join(said)}" for key, said in errors.items()] or [str(ex)]

    def remove(id):
        if confirming != id:
            confirming = id
            return
        confirming = None
        problems = []
        try:
            __DELETE__(id)
        except RpcError as ex:
            problems = [str(ex)]
        load(found["page"])

    return (
        <section class="crud">
            <style>{STYLE}</style>
            <header>
                <h1>__TITLE__</h1>__SEARCH_BOX__
                <button class="main" onClick={lambda: open_form(None)}>New __NOUN__</button>
            </header>
            {[<p class="problem" key={p}>{p}</p> for p in problems]}
            {(
                <form onSubmit={save}>
                    <strong>{f"Edit __NOUN__ #{editing}" if editing is not None else "New __NOUN__"}</strong>
__INPUTS__
                    <div>
                        <button class="main" type="submit">Save</button>
                        <button type="button" onClick={lambda: (draft := None)}>Cancel</button>
                    </div>
                </form>
            ) if draft is not None else None}
            <table>
                <thead>
                    <tr>
__HEADERS__
                        <th></th>
                    </tr>
                </thead>
                <tbody>
                    {<tr><td colspan="__SPAN__">Nothing here yet.</td></tr> if not found["items"] else [
                        <tr key={row["id"]}>
__CELLS__
                            <td>
                                <button class="edit" onClick={lambda: open_form(row)}>Edit</button>
                                <button class="delete" onClick={lambda: remove(row["id"])}>{"Really delete?" if confirming == row["id"] else "Delete"}</button>
                            </td>
                        </tr>
                        for row in found["items"]
                    ]}
                </tbody>
            </table>
            <footer>
                <span>{found["total"]} in all, page {found["page"]} of {found["pages"]}</span>
                <button disabled={found["page"] <= 1} onClick={lambda: load(found["page"] - 1)}>Previous</button>
                <button disabled={found["page"] >= found["pages"]} onClick={lambda: load(found["page"] + 1)}>Next</button>
            </footer>
        </section>
    )
'''

# --- lynpy new ---------------------------------------------------------------

_STYLE_CSS = """body { font-family: system-ui, -apple-system, sans-serif; margin: 0; background: #0f172a; color: #e2e8f0; }
header { background: #1e293b; border-bottom: 1px solid #334155; padding: 14px 24px; display: flex; gap: 16px; align-items: center; }
header a { color: #93c5fd; text-decoration: none; font-weight: 600; }
main { max-width: 820px; margin: 32px auto; padding: 0 20px; }
.card { background: #1e293b; border: 1px solid #334155; border-radius: 10px; padding: 24px; }
button { background: #2563eb; color: white; border: none; border-radius: 6px; padding: 8px 14px; font-weight: 600; cursor: pointer; }
input { background: #0f172a; border: 1px solid #475569; color: #f8fafc; padding: 8px 12px; border-radius: 6px; }
"""

_LAYOUT = '''def Layout(children=None):
    Page.head('<link rel="stylesheet" href="/style.css">')
    return (
        <div>
            <header>
                <strong>lyn-python</strong>
                <a href="/">Home</a>
                <a href="/about">About</a>__LINKS__
            </header>
            <main>{children}</main>
        </div>
    )
'''

_INDEX = '''import platform
from datetime import datetime

def greet_server(name: str) -> str:
    clean = str(name).strip() or "Pythonista"
    return f"Hello {clean} from Python {platform.python_version()} at {datetime.now().strftime('%H:%M:%S')}!"

def Index():
    Page.title("Welcome to lyn-python")
    name = state("Python Dev")
    reply = state("")

    def say_hi():
        reply = greet_server(name)

    return (
        <section class="card">
            <h1>Welcome to lyn-python</h1>
            <Counter />
            <hr />
            <div style="display:flex;gap:8px;margin-top:12px">
                <input value={name} onInput={lambda e: (name := e.target.value)} />
                <button onClick={say_hi}>Call Python Server</button>
            </div>
            {<p>{reply}</p> if reply != "" else None}
        </section>
    )
'''

_ABOUT = '''def About():
    Page.title("About — lyn-python")
    return (
        <section class="card">
            <h1>Zero-JS Static Page</h1>
            <p>This page has no state or handlers, so it ships 0 bytes of component JavaScript.</p>
        </section>
    )
'''

_API = '''from datetime import datetime, timezone

@route("/api/health")
def health():
    return {"ok": True, "time": datetime.now(timezone.utc).isoformat()}

@route("/api/echo/{id}")
def echo(id: int, q: str = ""):
    return {"id": id, "q": q}
'''

_BOOTSTRAP = '''"""Runs once per process (lynpy serve, lynpy migrate, lynpy queue:work), before any page or function."""

import os

from lyn import Auth, Db, Env, Live, Queue

root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
Env.load(os.path.join(root, ".env"))
# The database: DB_DATABASE in .env (lyn.json's "database" is used when this file connects none)
Db.connect(os.path.join(root, Env.get("DB_DATABASE", "database/app.sqlite")), wal=True, foreign_keys=True)
Queue.use_database()
Live.use_database()
# The column Auth.attempt() checks, and where an @auth page sends a visitor
Auth.configure(password_column="password_hash", login_redirect="/auth/login")
'''

# --minimal and --api: no database code (lyn.json's "database" still gives the app one)
_BOOTSTRAP_PLAIN = '''"""Runs once per process (lynpy serve, lynpy migrate, lynpy queue:work), before any page or function.
Connect a database, register services and middleware here: app.use(...)."""

import os

from lyn import Env

root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
Env.load(os.path.join(root, ".env"))
'''

_COUNTER = '''def Counter(start: int = 0):
    count = state(start)

    def inc():
        count += 1

    return (
        <div class="counter">
            <p>Clicked <strong>{count}</strong> times.</p>
            <button onClick={inc}>Increment</button>
        </div>
    )
'''

_USERS = '''def up(schema, db):
    def users(t):
        t.id()
        t.string("email").unique()
        t.string("password_hash")
        t.string("role", 40).default("member")
        t.timestamps()

    schema.create("users", users)


def down(schema, db):
    schema.drop("users")
'''

_API_AUTH = '''from lyn import Response

@route("/signup", method="POST")
@rate_limit(max=5, per=60)
def signup(email: str, password: str):
    clean = validate({"email": email, "password": password}, {"email": "required|email|max:254", "password": "required|min:8|max:200"})
    address = clean["email"].strip().lower()
    if Db.table("users").where("email", address).exists():
        return Response.redirect("/auth/signup?error=taken")
    Db.table("users").insert({"email": address, "password_hash": Auth.hash_password(clean["password"])})
    Auth.attempt(email=address, password=clean["password"])
    return Response.redirect("/dashboard")

@route("/login", method="POST")
@rate_limit(max=5, per=60)
def login(email: str, password: str):
    if not Auth.attempt(email=email.strip().lower(), password=password):
        return Response.redirect("/auth/login?error=1")
    return Response.redirect("/dashboard")

@route("/logout", method="POST")
def logout():
    Auth.logout()
    return Response.redirect("/")
'''

_LOGIN = '''def Login(request=None):
    Page.title("Sign in")
    return (
        <form method="post" action="/login" class="card">
            <h1>Sign in</h1>
            {<p>Wrong email or password.</p> if request.query.get("error") else None}
            <input name="email" type="email" placeholder="Email" />
            <input name="password" type="password" placeholder="Password" />
            <button type="submit">Sign in</button>
            <p><a href="/auth/signup">Create an account</a></p>
        </form>
    )
'''

_SIGNUP = '''def Signup(request=None):
    Page.title("Create an account")
    return (
        <form method="post" action="/signup" class="card">
            <h1>Create an account</h1>
            {<p>There is an account with this email already.</p> if request.query.get("error") else None}
            <input name="email" type="email" placeholder="Email" />
            <input name="password" type="password" minlength="8" placeholder="Password (8+ characters)" />
            <button type="submit">Sign up</button>
        </form>
    )
'''

_DASHBOARD = '''@auth
def Dashboard():
    Page.title("Dashboard")
    return (
        <section class="card">
            <h1>Hello {Auth.user()["email"]}</h1>
            <form method="post" action="/logout"><button type="submit">Sign out</button></form>
        </section>
    )
'''


def app_name(folder: str) -> str:
    """The app's name from its folder: my-shop is "My Shop"."""
    words = [w for w in re.split(r"[\W_]+", os.path.basename(os.path.normpath(folder))) if w]
    return " ".join(w[:1].upper() + w[1:] for w in words) or "My App"


def _env_text(value: str) -> str:
    """A value of a .env file that is read back as it was: one line in double quotes, single ones around a backslash."""
    value = " ".join(value.split())
    return f"'{value}'" if "\\" in value else '"' + value.replace('"', '\\"') + '"'


def new_project(preset: str, stamp: str, name: str = "My App", extension: str = EXTENSIONS[0]) -> dict[str, str]:
    """The files of a new project, by path: the layout every Lyn port writes (docs/project-structure.md). `stamp`
    starts the name of its first migration; `extension`: of its source files."""
    files = _new_files(preset, stamp, name, extension)
    return {f"{stem(path)}.{extension}" if source_extension(path) else path: content for path, content in files.items()}


def _new_files(preset: str, stamp: str, name: str, extension: str) -> dict[str, str]:
    config = {
        "name": name,
        "sources": ["ui"],
        "pages": "ui/pages",
        "components": "ui/components",
        "extension": extension,
        "public": "public",
        "cache": ".lyn-cache",
        "navigation": "spa",
        "bootstrap": "app/bootstrap.py",
        "database": "database/app.sqlite",
        "migrations": "database/migrations",
        "port": 8080,
    }
    links = '\n                <a href="/dashboard">Dashboard</a>' if preset == "saas" else ""
    files = {
        "lyn.json": json.dumps(config, indent=4, ensure_ascii=False).replace('[\n        "ui"\n    ]', '["ui"]') + "\n",
        # Sessions and signed links use APP_KEY: without one, each start would sign everyone out
        ".env": (
            f"APP_ENV=local\nAPP_NAME={_env_text(name)}\nAPP_KEY={secrets.token_hex(32)}\n"
            "# The SQLite file (lyn.json \"database\"); app/bootstrap.py may connect another database\n"
            "DB_DATABASE=database/app.sqlite\n"
        ),
        ".gitignore": ".env\n.lyn-cache/\ndatabase/*.sqlite\ndatabase/*.sqlite-*\n__pycache__/\n",
        "app/bootstrap.py": _BOOTSTRAP if preset == "saas" else _BOOTSTRAP_PLAIN,
        "public/style.css": _STYLE_CSS,
        "database/migrations/.gitkeep": "",
    }
    if preset == "api":
        files |= {"ui/api/endpoints.lynpy": _API, "ui/pages/.gitkeep": "", "ui/components/.gitkeep": ""}
        return files
    files |= {
        "ui/pages/layout.lynpy": _LAYOUT.replace("__LINKS__", links),
        "ui/pages/index.lynpy": _INDEX,
        "ui/pages/about.lynpy": _ABOUT,
        "ui/components/Counter.lynpy": _COUNTER,
    }
    if preset == "saas":
        files |= {
            f"database/migrations/{stamp}_create_users.py": _USERS,
            "ui/api/auth.lynpy": _API_AUTH,
            "ui/pages/auth/login.lynpy": _LOGIN,
            "ui/pages/auth/signup.lynpy": _SIGNUP,
            "ui/pages/dashboard.lynpy": _DASHBOARD,
        }
    return files


def entry_file(kind: str) -> str:
    """wsgi.py or asgi.py: what the production server loads."""
    name, value = ("application", "wsgi_app") if kind == "wsgi" else ("app", "AsgiApp")
    return f"import os\n\nfrom lyn import {value}\n\n{name} = {value}(os.path.dirname(os.path.abspath(__file__)))\n"


# Words that are a plural already, or have none
_NO_PLURAL = frozenset("people children men women data media series species news information equipment staff feedback".split())


def _table_name(name: str) -> str:
    """A new table's name: blog_post -> blog_posts, people -> people."""
    return name if name.rpartition("_")[2] in _NO_PLURAL else plural(name)


def crud_model(name: str) -> str:
    """The model of a CRUD page from what was typed: `Task` as it is, a table's name (`blog_posts`) as `BlogPost`."""
    raw = str(name).strip()
    if re.fullmatch(r"[a-z][a-z0-9_]*", raw):
        words = [w for w in raw.split("_") if w]
        if words[-1] not in _NO_PLURAL and not words[-1].endswith(("us", "is")):
            words[-1] = singular(words[-1])
        raw = "".join(w.capitalize() for w in words)
    return raw


def _crud_of(conn: Connection, typed: str) -> tuple[Crud, bool]:
    """The CRUD page's names, and whether its table is there already. What was typed may be a table's name, which is
    then used as it is (`people`, not `peoples`), or a model's (`Task`: the table tasks, or task when that exists)."""
    # (only PostgreSQL tells Users from users)
    tables = {t if conn.dialect == "postgres" else t.lower(): t for t in conn.tables()}
    same = str if conn.dialect == "postgres" else str.lower
    raw = tables.get(same(str(typed).strip()), str(typed).strip())
    if raw in tables.values():
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", raw):
            raise ScaffoldError(f"The table {raw} can't have a page made for it: its name has more than letters, digits and _")
        return Crud(crud_model(snake(raw)), table=raw), True
    crud = Crud(crud_model(raw))
    for name in (crud.table, plural(crud.name), crud.name):
        if name in tables:
            return Crud(crud.model, table=tables[name]), True
    return crud, False


def _remove(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


# Two clicks on Generate are two requests at once
_crud_lock = threading.Lock()


def generate_crud(
    project: object,
    model: str,
    *,
    fields: str | None = None,
    virtual: bool = False,
    guard: str = "@auth",
    overwrite: bool = False,
    stamp: str | None = None,
) -> dict[str, object]:
    """Writes the CRUD page of `model` into the project's pages folder (`lynpy make:crud`, Studio's CRUD generator).

    Reads the table's columns, or makes the table (a migration, run at once) from `fields`. Returns the page's
    `path`, `component`, `table` and `route`, the `migration` file made (or None) and the columns `left_out`. An app
    that compiled before still does: if the new page doesn't fit in it, nothing is written."""
    with _crud_lock:
        return _generate_crud(project, model, fields, virtual, guard, overwrite, stamp)


def _generate_crud(
    project: object, model: str, fields: str | None, virtual: bool, guard: str, overwrite: bool, stamp: str | None
) -> dict[str, object]:
    from datetime import datetime, timezone

    from .compiler.file_compiler import FileCompiler
    from .db import Db
    from .migrations import Migrator

    cfg = project.config  # type: ignore[attr-defined]
    wanted = parse_fields(fields) if fields else None
    if cfg.pages_path is None:
        raise ScaffoldError('This app has no pages folder ("pages" in lyn.json)')
    conn = Db.connection()
    crud, there = _crud_of(conn, model)
    path = target(cfg.pages_path, crud.file, cfg.extension)
    if os.path.lexists(path) and not overwrite:
        raise ScaffoldError(f"{path} exists already: pass --force to replace it")
    if os.path.islink(path):
        raise ScaffoldError(f"{path} is a symbolic link: replace it by hand")
    others = {
        fn.name
        for file, cf in project.compiled_files.items()  # type: ignore[attr-defined]
        if file != path
        for fn in cf.functions
        if fn.called_from_handlers
    }
    for fn in crud.functions:
        if fn in others:
            raise ScaffoldError(f"{fn}() is a server function of another page already: rename it first")

    left_out: list[str] = []
    new_table = not there
    if new_table and wanted is None:
        raise ScaffoldError(f"There is no table {crud.table}: say what it holds with --fields=title:string,done:boolean")
    if there and "id" not in {c["name"] for c in conn.columns(crud.table)}:
        raise ScaffoldError(f"The table {crud.table} has no id column, which the page finds a row by")
    if wanted is None:
        wanted, left_out, crud.needed = read_fields(conn, crud.table)
    elif not new_table:
        columns = {c["name"] for c in conn.columns(crud.table)}
        for f in wanted:
            if f.name not in columns:
                raise ScaffoldError(f"The table {crud.table} has no column {f.name}")
    if not wanted:
        raise ScaffoldError(f"{crud.table} has no columns to show: name them with --fields")
    crud.fields = wanted

    code = crud_page(crud, guard, virtual=virtual)
    FileCompiler.compile_source(code, path)  # never leave a page that doesn't compile

    directory, made = cfg.migrations_path, None
    if new_table:
        waiting = [m.name for m in Migrator.files(directory) if m.name.endswith(f"_create_{crud.table}")]
        if waiting:
            raise ScaffoldError(f"The migration {waiting[0]} makes the table {crud.table}: run it first (lynpy migrate)")
        name = f"{stamp or datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}_create_{crud.table}"
        made = os.path.join(directory, name + ".py")
    problem = project.new_problem()  # type: ignore[attr-defined]
    before = None
    if os.path.isfile(path):
        with open(path, "rb") as fh:
            before = fh.read()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as out:
            out.write(code)
        why = problem()
        if why is not None:
            raise ScaffoldError(f"The page doesn't fit in this app, so it wasn't made: {why}")
        if made is not None:
            os.makedirs(directory, exist_ok=True)
            with open(made, "x", encoding="utf-8") as out:
                out.write(migration(crud.table, wanted))
            Migrator().run([(m.name, m.up) for m in Migrator.files(directory) if m.name == name])
    except BaseException:
        if before is None:
            _remove(path)
        else:
            with open(path, "wb") as fh:
                fh.write(before)
        if made is not None and not conn.has_table(crud.table):
            _remove(made)
        raise
    return {
        "path": path,
        "component": crud.component,
        "table": crud.table,
        "route": crud.route,
        "migration": made,
        "left_out": left_out,
        "guard": guard,
    }
