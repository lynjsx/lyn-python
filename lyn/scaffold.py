"""What `lynpy new`, `make:crud` and the other `make:` commands write.

`make:crud Task` writes a page that lists, searches, sorts, pages, creates, edits and deletes the rows of a table, behind
sign-in. Every name that goes into the code is checked to be a plain identifier, and labels are written as string
literals, so neither a table nor a `--fields` list can put code in the page.
"""

from __future__ import annotations

import json
import re
import secrets
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from .errors import LynError
from .model import plural, snake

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
    model: str
    fields: list[Field] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[A-Z][A-Za-z0-9]*", self.model):
            raise ScaffoldError(f"Model name '{self.model}' must be CamelCase letters and digits, e.g. Task or BlogPost")
        self.name = snake(self.model)
        self.table = plural(self.name)
        self.component = "".join(p.capitalize() for p in self.table.split("_"))
        self.title = self.table.replace("_", " ").capitalize()
        self.functions = (f"list_{self.table}", f"save_{self.name}", f"delete_{self.name}")
        self.file = f"{self.table}.lynpy"
        self.route = "/" + self.table.replace("_", "-")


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


def read_fields(conn: Connection, table: str) -> tuple[list[Field], list[str]]:
    """The fields of a table's columns, and the names of those left out."""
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
    return kept, left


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
        to = "int" if f.type == "integer" else "float"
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


def crud_page(crud: Crud, guard: str) -> str:
    """The page's code. `guard` is the line above each function: `@auth`, `@auth("ability")` or nothing."""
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
        "ROW": "".join(f"        {_lit(f.name)}: {_stored(f)},\n" for f in crud.fields),
        "LABELS": ", ".join(f"{_lit(f.name)}: {_lit(f.label)}" for f in crud.fields),
        "BLANK": ", ".join(f"{_lit(f.name)}: {empty.get(f.type, lambda f: _lit(''))(f)}" for f in crud.fields),
        "INPUTS": "\n".join(map(_input, crud.fields)),
        "HEADERS": "\n".join(map(_header, crud.fields)),
        "CELLS": "\n".join(map(_cell, crud.fields)),
        "SPAN": str(len(crud.fields) + 1),
    }
    return re.sub(r"__([A-Z_]+?)__", lambda m: subs[m.group(1)], _CRUD)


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


# Server function: one page of rows. Its arguments come from the browser, so `sort` is checked against the columns.
__GUARD__def __LIST__(search: str = "", sort: str = "id", direction: str = "desc", page: int = 1):
    per_page = 15
    rows = Db.table("__TABLE__")
    # Only someone's own rows? rows = rows.where("user_id", Auth.user()["id"]), and the same in the functions below
__SEARCH__    total = rows.count()
    pages = max(1, (total + per_page - 1) // per_page)
    page = min(max(1, page), pages)
    columns = [__COLUMNS__]
    rows = rows.select(columns).order_by(sort if sort in columns else "id", "asc" if direction == "asc" else "desc")
    items = rows.limit(per_page).offset((page - 1) * per_page).get()
    return {"items": items, "total": total, "page": page, "pages": pages}


# Server function: checks the form, then inserts a row (id 0) or updates one. Only the columns named here are written.
__GUARD__@rate_limit(max=60, per=60)
def __SAVE__(id: int, values: dict):
    clean = validate({key: None if value == "" else value for key, value in values.items()}, {
__RULES__    })
    row = {
__ROW__    }
    if id > 0:
        Db.table("__TABLE__").where("id", id).update(row)
        return id
    return Db.table("__TABLE__").insert(row)


__GUARD__@rate_limit(max=60, per=60)
def __DELETE__(id: int):
    Db.table("__TABLE__").where("id", id).delete()
    return True


__GUARD__def __COMPONENT__():
    Page.title("__TITLE__")
    found = state(__LIST__())
    search = state("")
    sort = state("id")
    direction = state("desc")
    draft = state(None)  # the form's values, None while it is closed
    editing = state(0)  # the id of the row being edited, 0 for a new one
    problems = state([])
    confirming = state(0)  # the row whose Delete was clicked once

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
        editing = row["id"] if row else 0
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
        confirming = 0
        __DELETE__(id)
        load(found["page"])

    return (
        <section class="crud">
            <style>{STYLE}</style>
            <header>
                <h1>__TITLE__</h1>__SEARCH_BOX__
                <button class="main" onClick={lambda: open_form(None)}>New __NOUN__</button>
            </header>
            {(
                <form onSubmit={save}>
                    <strong>{f"Edit __NOUN__ #{editing}" if editing > 0 else "New __NOUN__"}</strong>
                    {[<p class="problem" key={p}>{p}</p> for p in problems]}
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
    count = state(0)
    name = state("Python Dev")
    reply = state("")

    def inc():
        count += 1

    def say_hi():
        reply = greet_server(name)

    return (
        <section class="card">
            <h1>Welcome to lyn-python</h1>
            <p>Clicked <strong>{count}</strong> times.</p>
            <button onClick={inc}>Increment</button>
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

_BOOTSTRAP = '''"""Runs once per process: lynpy serve, lynpy migrate, lynpy queue:work."""

import os

from lyn import Auth, Db, Env, Live, Queue

here = os.path.dirname(os.path.abspath(__file__))
if os.path.exists(os.path.join(here, ".env")):
    Env.load(os.path.join(here, ".env"))
os.makedirs(os.path.join(here, "storage"), exist_ok=True)
Db.connect(os.path.join(here, "storage", "app.sqlite3"), wal=True, foreign_keys=True)
Queue.use_database()
Live.use_database()
# The column Auth.attempt() checks, and where an @auth page sends a visitor
Auth.configure(password_column="password_hash", login_redirect="/auth/login")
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


# The options of VS Code's Run and Debug view (docs/studio-lsp-testing.md, "Debug in VS Code")
_BROWSER = {
    "type": "chrome",
    "request": "launch",
    "webRoot": "${workspaceFolder}",
    "skipFiles": ["**/_lyn/**"],
}
_SERVER = {
    "type": "debugpy",
    "request": "launch",
    "module": "lyn",
    "args": ["serve", "--port", "8090"],
    "cwd": "${workspaceFolder}",
    "console": "integratedTerminal",
}
VSCODE = {
    ".vscode/launch.json": {
        "version": "0.2.0",
        "configurations": [
            {
                "name": "Lyn: full stack (server + browser)",
                **_SERVER,
                "serverReadyAction": {
                    "pattern": "lyn-python dev server listening on (https?://\\S+)",
                    "action": "startDebugging",
                    "name": "Lyn: browser for full stack",
                },
            },
            {"name": "Lyn: server only", **_SERVER},
            {"name": "Lyn: browser only", **_BROWSER, "url": "http://127.0.0.1:8080", "preLaunchTask": "lynpy serve"},
            {
                "name": "Lyn: browser for full stack",
                **_BROWSER,
                "url": "http://127.0.0.1:8090",
                "presentation": {"hidden": True},
            },
        ],
    },
    ".vscode/tasks.json": {
        "version": "2.0.0",
        "tasks": [
            {
                "label": "lynpy serve",
                "type": "shell",
                "command": "lynpy serve --reuse",
                "options": {"cwd": "${workspaceFolder}"},
                "isBackground": True,
                "problemMatcher": {
                    "owner": "lyn",
                    "pattern": {"regexp": "^(__lyn_none__)(\\d+)(.*)$", "file": 1, "line": 2, "message": 3},
                    "background": {
                        "activeOnStart": True,
                        "beginsPattern": "^__lyn_none__$",
                        "endsPattern": "lyn-python dev server (listening|already running) on",
                    },
                },
            }
        ],
    },
    ".vscode/settings.json": {"debug.allowBreakpointsEverywhere": True},
}


def new_project(preset: str, stamp: str) -> dict[str, str]:
    """The files of a new project, by path. `stamp` starts the name of its first migration."""
    config = {"sources": ["ui"], "pages": "ui/pages", "cache": ".lyn-cache", "navigation": "spa", "public": "public"}
    if preset == "saas":
        config["bootstrap"] = "bootstrap.py"
    links = '\n                <a href="/dashboard">Dashboard</a>' if preset == "saas" else ""
    files = {
        "lyn.json": json.dumps(config, indent=2) + "\n",
        "public/style.css": _STYLE_CSS,
        "ui/pages/layout.lynpy": _LAYOUT.replace("__LINKS__", links),
        "ui/pages/index.lynpy": _INDEX,
        "ui/pages/about.lynpy": _ABOUT,
        **{name: json.dumps(content, indent=2) + "\n" for name, content in VSCODE.items()},
    }
    if preset == "api":
        files["ui/api.lynpy"] = _API
    if preset == "saas":
        files |= {
            "bootstrap.py": _BOOTSTRAP,
            f"database/migrations/{stamp}_create_users.py": _USERS,
            # Sessions are signed with it: without one, each start would sign everyone out
            ".env": f"LYN_APP_SECRET={secrets.token_hex(32)}\n",
            ".gitignore": ".env\n.lyn-cache/\nstorage/\n__pycache__/\n",
            "ui/api_auth.lynpy": _API_AUTH,
            "ui/pages/auth/login.lynpy": _LOGIN,
            "ui/pages/auth/signup.lynpy": _SIGNUP,
            "ui/pages/dashboard.lynpy": _DASHBOARD,
        }
    return files


def entry_file(kind: str) -> str:
    """wsgi.py or asgi.py: what the production server loads."""
    name, value = ("application", "wsgi_app") if kind == "wsgi" else ("app", "AsgiApp")
    return f"import os\n\nfrom lyn import {value}\n\n{name} = {value}(os.path.dirname(os.path.abspath(__file__)))\n"
