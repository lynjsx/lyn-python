"""What Studio's and the Admin Console's pages show that differs between Lyn ports.

The pages themselves (lyn/devui/*) are the same files in every Lyn port, byte for byte; this module gives them
lyn-python's name, version, language and file extension, the sections it has, and its hints and code samples. See
docs/studio-api.md. Texts are trusted HTML written here (never user data): the pages put them in as they are.
"""

from __future__ import annotations

import json
import os
import platform
from typing import Any

from .version import VERSION

DEVUI_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "devui")
ADMIN_DOCS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "admin-docs.json")

# The Studio sections (tab.section) there are here; the page hides the others. lyn-python has them all, but for durable
# workflows and tracing, which it doesn't have at all. (Mails are kept in development only, and so is Studio on.)
STUDIO_FEATURES = [
    "overview.summary", "overview.env", "overview.cache",
    "routes.pages", "routes.endpoints", "routes.rpc", "routes.services", "routes.playground",
    "graph",
    "auth.impersonation", "auth.matrix", "auth.global", "auth.builtin",
    "db.tables", "db.sql", "db.migrations", "db.queue", "db.connections",
    "activity.live", "activity.schedules", "activity.mail",
    "ui.catalog", "ui.remote", "ui.crud", "ui.export", "ui.install",
    "profiler",
    "diagnostics", "diagnostics.files",
]  # fmt: skip

# Every Admin Console feature; the page hides the tabs of the ones a port leaves out
ADMIN_FEATURES = ["groups", "login", "devLogin", "rbac", "rbac.inspect", "docs", "csv.import", "csv.export"]


def framework(extension: str = "lynpy") -> dict[str, Any]:
    """`extension`: the one of the project's generators (Config.extension)."""
    from .ui.registry import DEFAULT_REPO

    return {
        "name": "Lyn Python",
        "id": "lyn-python",
        "lang": "python",
        "version": VERSION,
        "fileExt": f".{extension}",
        "runtime": "Python",
        "runtimeVersion": platform.python_version(),
        "componentsRepo": DEFAULT_REPO,
        "keywords": ["def", "import", "from", "None", "True", "False", "self", "lambda", "with", "pass", "async",
                     "await", "elif", "not", "in", "is", "dict", "list", "str", "lynpy", "pip", "python"],
    }  # fmt: skip


def studio_text() -> dict[str, str]:
    return {
        "envEmpty": "No .env variables loaded with <code>Env.load()</code>, and no matching environment variables set.",
        "cacheEmpty": "Nothing is cached. Keep a slow result with <code>Cache.remember(key, fn, ttl=seconds)</code>.",
        "servicesEmpty": (
            "No remote microservices registered. Call <code>Service.register(\"billing\", \"http://...\")</code> in "
            "app/bootstrap.py and mark the functions it runs with <code>@service(\"billing\")</code>."
        ),
        "rpcPlaceholder": "Server function name (e.g. save_todo)",
        "middlewareEmpty": (
            "No global middlewares registered with <code>app.use(...)</code> or lyn.json's <code>\"middleware\"</code>."
        ),
        "accountsEmpty": (
            "No accounts discovered. Connect a DB with a <code>users</code> table, or name yours with "
            "<code>Auth.configure(table=...)</code>."
        ),
        "dbNotConnected": (
            "No database connected. Call <code>Db.connect(\"database/app.sqlite\")</code> in app/bootstrap.py, or set "
            "<code>\"database\"</code> in lyn.json."
        ),
        "queueEmpty": "No active or delayed jobs. Dispatch one with <code>Queue.dispatch(\"job_name\", {...})</code>.",
        "queueProgressEmpty": "No tracked progress yet. Call <code>job.progress(pct, message)</code> inside a job handler.",
        "liveEmpty": (
            "No channels. Pages may follow one after <code>Live.channel(\"orders\", lambda user: user is not None)</code> in "
            "app/bootstrap.py."
        ),
        "liveEventsEmpty": "No events yet. The app sends one with <code>Live.notify(\"orders\", {\"id\": 1})</code>.",
        "schedulesEmpty": (
            "No scheduled tasks. Add one with <code>Schedule.daily_at(\"clean-up\", \"03:00\", clean_up)</code> in "
            "app/bootstrap.py."
        ),
        "schedulesNote": (
            "Due tasks run while <code>lynpy schedule:work</code> runs, or when cron calls <code>lynpy schedule:run</code> every "
            "minute. The dev server doesn't start them. The lock of <code>without_overlapping</code> is in the app's Cache store: "
            "one in memory (the default) doesn't reach other processes, and Run now is one."
        ),
        "mailEmpty": (
            "No mails yet. Studio lists here what the app sends with <code>Mail.deliver(to=..., subject=..., html=...)</code>, "
            "in development only, for 24 hours."
        ),
        "crudAuthLabel": "Protect with <code>@auth</code>",
        "bundlePlaceholder": '{"schema":"lyn-ui/v1","language":"python","name":"MyCard","source":"def MyCard(title: str): ..."}',
    }


_ADMIN_EMPTY_CODE = '''from lyn import Admin
from lyn.http.uploaded_file import UploadedFile

@admin(group="Users", type=Admin.TABLE, title="All Users")
@route("/api/admin/users")
def list_admin_users(search: str = ""):
    ...

@admin(group="Users", type=Admin.IMPORT, title="Import Users CSV", columns=["name", "email", "role"])
@route("/api/admin/users/import", method="POST")
def import_admin_users(file: UploadedFile, dry_run: bool = False):
    ...
'''

_GROUP_SNIPPET = '''# app/bootstrap.py — Tab configuration for "{name}"
from lyn import Admin

Admin.group({nameJson}, icon={iconJson}, order={order}, description={descriptionJson})

# Add another endpoint or admin-only function to this tab (in a .lynpy file):
@admin(group={nameJson}, type=Admin.TABLE, title="New Panel", order={nextOrder})
@route("/api/admin/{slug}/example")
def example_{slugIdent}():
    return {"items": []}
'''


def admin_text() -> dict[str, str]:
    return {
        "emptyTitle": "Quickstart — Decorate Endpoints &amp; Functions with @admin",
        "emptyIntro": (
            "No admin endpoints or server functions were discovered yet. Add <code>@admin(...)</code> to any "
            "<code>@route</code> endpoint, RPC server function, or plain <code>.lynpy</code> function (or create routes "
            "under <code>/api/admin/*</code>):"
        ),
        "emptyCode": _ADMIN_EMPTY_CODE,
        "discoveryAttribute": "@admin",
        "discoveryRegistered": "Admin.register()",
        "groupSnippet": _GROUP_SNIPPET,
        "permissionAttr": "@permission",
        "rbacDbWarn": (
            "<strong>Database not connected:</strong> Discovered Permission Objects from <code>.lynpy</code> files are "
            "shown read-only. Connect a database with <code>Db.connect()</code> to create Roles and User Groups."
        ),
        "rbacNoPermissions": (
            "No permission objects match. Add <code>&lt;div permission=\"key\"&gt;</code> or "
            "<code>is_allowed(\"key\")</code> in a <code>.lynpy</code> component, or define a custom permission object "
            "in the Permission Objects tab."
        ),
    }


def admin_docs() -> dict[str, Any]:
    """The Admin Console's Docs tab: sections of HTML with the tokens docs/studio-api.md lists."""
    try:
        with open(ADMIN_DOCS_FILE, "r", encoding="utf-8") as fh:
            docs = json.load(fh)
    except (OSError, ValueError):
        return {"sections": []}
    return docs if isinstance(docs, dict) else {"sections": []}


def read_ui_file(name: str) -> str:
    with open(os.path.join(DEVUI_DIR, name), "r", encoding="utf-8", newline="") as fh:
        return fh.read()


def json_for_script(value: Any) -> str:
    """JSON that is safe inside a <script>: < > & ' " escaped as \\u003C ... (/ left as it is)."""
    import re

    raw = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    # A quote inside a string is written \" by json.dumps: as \u0022 here (string delimiters stay as they are)
    raw = re.sub(r'\\(.)', lambda m: "\\u0022" if m.group(1) == '"' else m.group(0), raw)
    for ch, rep in (("<", "\\u003C"), (">", "\\u003E"), ("&", "\\u0026"), ("'", "\\u0027")):
        raw = raw.replace(ch, rep)
    return raw


def fill(template: str, values: dict[str, str]) -> str:
    """Replaces each placeholder in one pass: a value that holds another placeholder's name is left alone."""
    import re

    if not values:
        return template
    pattern = re.compile("|".join(re.escape(k) for k in sorted(values, key=len, reverse=True)))
    return pattern.sub(lambda m: values[m.group(0)], template)
