"""What `lynpy new` writes: an app in the layout every Lyn port uses (docs/project-structure.md). The starters:

    default  a first page, sign-up, sign-in and a dashboard
    minimal  a first page
    api      JSON endpoints and no pages
    saas     the default one, with projects that belong to who made them, and settings
"""

from __future__ import annotations

import json
import os
import re
import secrets

from ._sources import EXTENSIONS, stem
from ._sources import extension as source_extension
from .migrations import next_stamp

PRESETS = ("default", "minimal", "api", "saas")

_STYLE_CSS = """body { font-family: system-ui, -apple-system, sans-serif; margin: 0; background: #0f172a; color: #e2e8f0; }
header { background: #1e293b; border-bottom: 1px solid #334155; padding: 14px 24px; display: flex; gap: 16px; align-items: center; }
a { color: #93c5fd; }
header a { text-decoration: none; font-weight: 600; }
main { max-width: 820px; margin: 32px auto; padding: 0 20px; }
.card { background: #1e293b; border: 1px solid #334155; border-radius: 10px; padding: 24px; }
.error { color: #fca5a5; }
label { display: block; margin: 12px 0; }
label input, label select { display: block; width: 100%; box-sizing: border-box; margin-top: 4px; }
button { background: #2563eb; color: white; border: none; border-radius: 6px; padding: 8px 14px; font-weight: 600; cursor: pointer; }
input, select { background: #0f172a; border: 1px solid #475569; color: #f8fafc; padding: 8px 12px; border-radius: 6px; font: inherit; }
"""

_LAYOUT = '''# Around every page. It stays while the page inside it changes.
def Layout(children=None):
    Page.head('<link rel="stylesheet" href="/style.css">')
    return (
        <div>
            <header>
                <strong>__NAME__</strong>
__LINKS__            </header>
            <main>{children}</main>
        </div>
    )
'''

_INDEX = '''import platform
from datetime import datetime

# Runs on the server: the browser calls it like any function
def greet_server(name: str) -> str:
    clean = str(name).strip() or "Pythonista"
    return f"Hello {clean} from Python {platform.python_version()} at {datetime.now().strftime('%H:%M:%S')}!"

def Index():
    name = state("Python Dev")
    reply = state("")

    def say_hi():
        reply = greet_server(name)

    return (
        <section class="card">
            <h1>__NAME__</h1>
            <Counter />
            <hr />
            <div style="display:flex;gap:8px;margin-top:12px">
                <input value={name} onInput={lambda e: (name := e.target.value)} />
                <button onClick={say_hi}>Call Python Server</button>
            </div>
            {<p>{reply}</p> if reply != "" else None}
__SIGN_IN__        </section>
    )
'''

_ABOUT = '''def About():
    Page.title("About")
    return (
        <section class="card">
            <h1>Zero-JS Static Page</h1>
            <p>This page has no state or handlers, so it ships 0 bytes of component JavaScript.</p>
        </section>
    )
'''

_API = '''"""JSON endpoints: curl http://127.0.0.1:8080/api/items
Anybody can call them: `@auth` above one asks for a sign-in (docs/auth-and-middleware.md has tokens for API clients)."""

from datetime import datetime, timezone

from lyn import Response

@route("/api/health")
def health():
    return {"ok": True, "time": datetime.now(timezone.utc).isoformat()}

@route("/api/echo/{id}")
def echo(id: int, q: str = ""):
    return {"id": id, "q": q}

@route("/api/items")
def items():
    return {"items": Db.table("items").select(["id", "title"]).order_by("id", "desc").limit(100).get()}

@route("/api/items", method="POST")
@rate_limit(max=60, per=60)
def add_item(title: str = ""):
    clean = validate({"title": title}, {"title": "required|min:2|max:200"})
    return Response.json({"id": Db.table("items").insert(clean), "title": clean["title"]}, status=201)

@route("/api/items/{id}", method="DELETE")
@rate_limit(max=60, per=60)
def delete_item(id: int):
    return {"deleted": Db.table("items").where("id", id).delete()}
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
Auth.configure(password_column="password_hash", login_redirect="/login")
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

_AUTH = '''"""Sign-up, sign-in and sign-out: what the forms in ui/pages/register and ui/pages/login send."""

from lyn import Response

@route("/register", method="POST")
@rate_limit(max=10, per=60)
def register(name: str = "", email: str = "", password: str = ""):
    try:
        clean = validate(
            {"name": name.strip(), "email": email.strip().lower(), "password": password},
            {"name": "required|max:100", "email": "required|email|max:254", "password": "required|min:8|max:200"},
        )
    except RpcError:
        return Response.redirect("/register?error=invalid")
    # Hashed before anything is looked up: the answer takes as long for an address that has an account
    password_hash = Auth.hash_password(clean["password"])
    with Db.transaction(immediate=True):
        taken = Db.table("users").where("email", clean["email"]).exists()
        if not taken:
            Db.table("users").insert({"name": clean["name"], "email": clean["email"], "password_hash": password_hash})
    if taken:
        return Response.redirect("/register?error=taken")
    Auth.login(Db.table("users").where("email", clean["email"]).first(), remember=Auth.SESSION_TTL)
    return Response.redirect("/dashboard")

# attempt() takes as long for an unknown address as for a wrong password
@route("/login", method="POST")
@rate_limit(max=10, per=60)
def login(email: str = "", password: str = ""):
    if not Auth.attempt(email=email.strip().lower(), password=password):
        return Response.redirect("/login?error=1")
    return Response.redirect("/dashboard")

@route("/logout", method="POST")
def logout():
    Auth.logout()
    return Response.redirect("/")
'''

# Where these pages were in an app that lyn-python 0.8 made with --saas
_MOVED = '''
@route("/auth/login")
def old_login():
    return Response.redirect("/login")

@route("/auth/signup")
def old_signup():
    return Response.redirect("/register")
'''

_REGISTER = '''def Register(request=None):
    Page.title("Sign up")
    problem = {
        "invalid": "Please give your name, an e-mail address, and a password of 8 characters or more.",
        "taken": "There is an account with this e-mail address already.",
    }.get(request.query.get("error", ""))
    return (
        <section class="card">
            <h1>Sign up</h1>
            {<p class="error" role="alert">{problem}</p> if problem else None}
            <form method="post" action="/register">
                <label>Name <input name="name" required maxlength="100" autocomplete="name" /></label>
                <label>E-mail <input name="email" type="email" required autocomplete="email" /></label>
                <label>Password, 8 characters or more <input name="password" type="password" required minlength="8" autocomplete="new-password" /></label>
                <button type="submit">Sign up</button>
            </form>
            <p>You have an account? <a href="/login">Sign in</a></p>
        </section>
    )
'''

_LOGIN = '''def Login(request=None):
    Page.title("Sign in")
    return (
        <section class="card">
            <h1>Sign in</h1>
            {<p class="error" role="alert">Wrong e-mail address or password.</p> if request.query.get("error") else None}
            <form method="post" action="/login">
                <label>E-mail <input name="email" type="email" required autocomplete="email" /></label>
                <label>Password <input name="password" type="password" required autocomplete="current-password" /></label>
                <button type="submit">Sign in</button>
            </form>
            <p>New here? <a href="/register">Sign up</a></p>
        </section>
    )
'''

_DASHBOARD = '''# For who is signed in: anybody else is sent to /login
@auth
def Dashboard():
    user = Auth.user()
    Page.title("Dashboard")
    return (
        <section class="card">
            <h1>Hello, {user["name"]}</h1>
            <p>You are signed in as {user["email"]}, with the role {user["role"]}.</p>
            <form method="post" action="/logout"><button type="submit">Sign out</button></form>
        </section>
    )
'''

_PROJECTS = '''"""Projects, each of the person who made it. @auth is above the page and above each function that the browser can call, and
every query asks for this person's rows only."""

def my_projects():
    return Db.table("projects").select(["id", "name", "plan"]).where("user_id", Auth.user()["id"]).order_by("id", "desc").get()

@auth
@rate_limit(max=60, per=60)
def add_project(name: str, plan: str):
    clean = validate({"name": name.strip(), "plan": plan}, {"name": "required|max:100", "plan": "required|in:free,pro"})
    Db.table("projects").insert({"name": clean["name"], "plan": clean["plan"], "user_id": Auth.user()["id"]})
    return my_projects()

@auth
@rate_limit(max=60, per=60)
def delete_project(id: int):
    Db.table("projects").where("id", id).where("user_id", Auth.user()["id"]).delete()
    return my_projects()

@auth
def Projects():
    Page.title("Projects")
    projects = state(my_projects())
    name = state("")
    plan = state("free")
    error = state("")

    def add():
        error = ""
        try:
            projects = add_project(name, plan)
            name = ""
        except RpcError as ex:
            error = str(ex)

    def remove(id):
        projects = delete_project(id)

    return (
        <section class="card">
            <h1>Your projects</h1>
            {<p class="error" role="alert">{error}</p> if error != "" else None}
            <label>Name <input value={name} maxlength="100" onInput={lambda e: (name := e.target.value)} /></label>
            <label>Plan <select value={plan} onChange={lambda e: (plan := e.target.value)}>
                <option value="free">Free</option>
                <option value="pro">Pro</option>
            </select></label>
            <button onClick={add}>Add project</button>
            <ul>
                {[<li key={p["id"]}>{p["name"]} ({p["plan"]}) <button onClick={lambda: remove(p["id"])}>Delete</button></li> for p in projects]}
            </ul>
        </section>
    )
'''

_SETTINGS = '''@auth
@rate_limit(max=20, per=60)
def save_name(name: str):
    clean = validate({"name": name.strip()}, {"name": "required|max:100"})
    Db.table("users").where("id", Auth.user()["id"]).update({"name": clean["name"]})
    return clean["name"]

@auth
def Settings():
    Page.title("Settings")
    name = state(Auth.user()["name"])
    said = state("")

    def save():
        try:
            name = save_name(name)
            said = "Saved."
        except RpcError as ex:
            said = str(ex)

    return (
        <section class="card">
            <h1>Settings</h1>
            <label>Your name <input value={name} maxlength="100" onInput={lambda e: (name := e.target.value)} /></label>
            <button onClick={save}>Save</button>
            <p role="status">{said}</p>
        </section>
    )
'''

_TABLES = {
    "users": (
        't.string("name", 100)', 't.string("email").unique()', 't.string("password_hash")', 't.string("role", 40).default("member")',
    ),
    "projects": ('t.integer("user_id").index()', 't.string("name", 100)', 't.string("plan", 20)'),
    "items": ('t.string("title")',),
}


def _table(name: str) -> str:
    columns = "".join(f"        {line}\n" for line in ("t.id()", *_TABLES[name], "t.timestamps()"))
    return (
        f"def up(schema, db):\n    def {name}(t):\n{columns}\n    schema.create(\"{name}\", {name})\n\n\n"
        f"def down(schema, db):\n    schema.drop(\"{name}\")\n"
    )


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
    signs_in = preset in ("default", "saas")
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
    files = {
        "lyn.json": json.dumps(config, indent=4, ensure_ascii=False).replace('[\n        "ui"\n    ]', '["ui"]') + "\n",
        # Sessions and signed links use APP_KEY: without one, each start would sign everyone out
        ".env": (
            f"# local, development and test are for developing. On a server: production\nAPP_ENV=local\nAPP_NAME={_env_text(name)}\n"
            f"# Signs sessions and links. Give each server its own\nAPP_KEY={secrets.token_hex(32)}\n"
            "# The SQLite file (lyn.json \"database\"); app/bootstrap.py may connect another database\n"
            "DB_DATABASE=database/app.sqlite\n"
        ),
        ".gitignore": ".env\n.lyn-cache/\ndatabase/*.sqlite*\nstorage/\ndist/\nbuild/\n__pycache__/\n.venv/\n",
        "app/bootstrap.py": _BOOTSTRAP if signs_in else _BOOTSTRAP_PLAIN,
        "public/style.css": _STYLE_CSS,
        "database/migrations/.gitkeep": "",
    }
    tables = ["users", "projects"] if preset == "saas" else ["users"] if signs_in else ["items"] if preset == "api" else []
    for table in tables:
        files[f"database/migrations/{stamp}_create_{table}.py"] = _table(table)
        stamp = next_stamp(stamp)
    if preset == "api":
        return files | {"ui/api/endpoints.lynpy": _API, "ui/pages/.gitkeep": "", "ui/components/.gitkeep": ""}

    shown = name if re.fullmatch(r"[\w .-]+", name) else "{" + json.dumps(name, ensure_ascii=False) + "}"
    links = {"/": "Home", "/about": "About"}
    if signs_in:
        links["/dashboard"] = "Dashboard"
    if preset == "saas":
        links |= {"/projects": "Projects", "/settings": "Settings"}
    asks = '            <p><a href="/register">Sign up</a> or <a href="/login">sign in</a></p>\n'
    texts = {
        "NAME": shown,
        "LINKS": "".join(f'                <a href="{to}">{text}</a>\n' for to, text in links.items()),
        "SIGN_IN": asks if signs_in else "",
    }

    def fill(code: str) -> str:
        return re.sub(r"__(NAME|LINKS|SIGN_IN)__", lambda m: texts[m.group(1)], code)

    files |= {
        "ui/pages/layout.lynpy": fill(_LAYOUT),
        "ui/pages/index.lynpy": fill(_INDEX),
        "ui/pages/about.lynpy": _ABOUT,
        "ui/components/Counter.lynpy": _COUNTER,
    }
    if signs_in:
        files |= {
            "ui/api/auth.lynpy": _AUTH + (_MOVED if preset == "saas" else ""),
            "ui/pages/login.lynpy": _LOGIN,
            "ui/pages/register.lynpy": _REGISTER,
            "ui/pages/dashboard.lynpy": _DASHBOARD,
        }
    if preset == "saas":
        files |= {"ui/pages/projects.lynpy": _PROJECTS, "ui/pages/settings.lynpy": _SETTINGS}
    return files


def entry_file(kind: str) -> str:
    """wsgi.py or asgi.py: what the production server loads."""
    name, value = ("application", "wsgi_app") if kind == "wsgi" else ("app", "AsgiApp")
    return f"import os\n\nfrom lyn import {value}\n\n{name} = {value}(os.path.dirname(os.path.abspath(__file__)))\n"
