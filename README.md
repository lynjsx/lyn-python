# Lyn Python (`.lynpy`)

> **Zero-dependency full-stack JSX-in-Python framework (`v0.8.0`)** — part of the [LynJSX](https://lynjsx.com) family alongside **Lyn PHP** (`.lyn`), **Lyn Ruby** (`.lynr`), **Lyn Go** (`.lyng`), and **Lyn Perl** (`.lynp`).

**[Lyn Python on lynjsx.com](https://lynjsx.com/python)** · [Guides](https://lynjsx.com/python/docs) · [Live demos](https://lynjsx.com/python/demo)

Write server-rendered HTML, reactive browser islands, HTML5 Drag-and-Drop, realtime `live()` subscriptions, durable job queues with live progress, native SQLite3 / DB-API queries, S3/R2 uploads, and component HTML emails **directly in modern Python 3.10+** — compiled natively with Python's built-in `ast` module, with **0 external PyPI dependencies** and **0 bytes of JS** on static pages.

## Quickstart

You need **Python 3.10 or newer** with `venv` and `pip`, and `git` (Node.js isn't needed):

```bash
sudo apt install python3 python3-venv git     # Ubuntu, Debian
brew install python git                       # macOS
```

Lyn is released on GitHub, not on PyPI. Install it into a virtual environment (Ubuntu, Debian and Homebrew refuse `pip install`
outside one):

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install "git+https://github.com/lynjsx/lyn-python@v0.8.0"
```

In a new terminal, run `. .venv/bin/activate` again first. For a `lynpy` that is always there, install it with
[pipx](https://pipx.pypa.io) instead: `pipx install "git+https://github.com/lynjsx/lyn-python@v0.8.0"`.

```bash
lynpy new my-app
cd my-app
lynpy migrate
lynpy serve
```

Open http://127.0.0.1:8080 and sign up at `/register`; Lyn Studio is at http://127.0.0.1:8080/_lyn/studio, Lyn Admin at
`/_lyn/admin`. Saved files show in the open page at once, with its state kept. `lynpy new` also has `--minimal`, `--api` (JSON
endpoints) and `--saas` (projects and settings). `lynpy make:crud Product --fields=name:string,price:float` makes a table and a
page to edit it.

## A Page

This page keeps notes, and every open browser sees a new one. In an app that `lynpy new` made, the command makes the table
`notes` (and a page at `/notes` to edit it), and the code goes into `ui/pages/index.lynpy`:

```bash
lynpy make:crud Note --fields=body:string
```

```python
# ui/pages/index.lynpy
def latest_notes():
    return Db.table("notes").order_by("id", "desc").limit(50).get()

def keep_note(text: str):
    clean = validate({"text": text}, {"text": "required|min:2|max:140"})
    Db.table("notes").insert({"body": clean["text"]})
    return latest_notes()

def Index():
    notes = live("notes", latest_notes())
    draft = state("")
    Page.title(f"Notes ({len(notes)})")

    def add():
        notes = keep_note(draft)
        draft = ""

    return (
        <section>
            <input value={draft} onInput={lambda e: (draft := e.target.value)} />
            <button onClick={add}>Add</button>
            <ul>{[
                <li key={n["id"]}>{n["body"]}</li>
                for n in notes
            ]}</ul>
        </section>
    )
```

That's the whole model:

- **Finished HTML on first paint.** Components render on the server in Python, so search engines and slow networks see full markup immediately.
- **Zero JS on static pages.** Static `.lynpy` components ship 0 bytes of JavaScript. Interactive islands tree-shake only the `__pe.py` helpers and runtime modules they actually use.
- **Direct Server Functions (RPC) with Zero `async`/`await`.** Calling a lowercase Python function from an event handler automatically emits an async RPC (`POST /_lyn/rpc`) with typed argument checking (`int`/`float`/`str`/`bool`/`list`/`dict`, `None` only when `Optional`; HTTP 400 otherwise), CSRF checks, `@auth` guards, `@rate_limit`, and `@service` offload.

## Full-Stack Batteries (0 PyPI Runtime Dependencies)

| Layer | Built-in Module | Highlights |
| --- | --- | --- |
| **UI & Islands** | `Compiler` + `BrowserRuntime` | Built-in `ast` parser, 0 B JS when static, zero `async`/`await`, tree-shaken `__pe.py`, comprehensions, f-strings, HTML5 DnD, reactive `Page.*`, `z_index` |
| **UI Components** | `lyn.ui.UiKit` | Built-in `DataTable`, `Pagination`, `VirtualList`, `CrudPanel` (`lynpy ui:add`), shareable `.lyn-ui.json` bundles (`ui:export`, `ui:install`) |
| **Config & `.env`** | `lyn.Env` | Zero-dep `.env` loader (`Env.load`, `Env.get`, `Env.int`, `Env.float`, `Env.bool`, `Env.require`) |
| **Database & ORM** | `lyn.Db` | Native stdlib `sqlite3` + PostgreSQL and MySQL through `psycopg` / `pymysql`, joins, upsert, `Model` with relations, casts and `live_channel`, schema builder, migration files with rollback (`lynpy migrate`), `lynpy make:crud` |
| **Cache & Redis** | `lyn.Cache` | `MemoryStore`, `FileStore`, and pure-Python TCP RESP2 `RedisStore` (`remember`, `increment`, TTL) |
| **Durable Queue** | `lyn.Queue` | Retries + exponential backoff, `unique_key` dedup, priorities, leases, `Queue.use_database()`, dead-letter recovery, live `job.progress(pct, msg)` → `live(f"job:{id}", job_progress(id))` |
| **Cron Scheduler** | `lyn.Schedule` | 5-field cron matcher (`every_minute`, `hourly`, `daily_at`, `weekly`), timezones, overlap locks, `lynpy schedule:run` and `schedule:work` |
| **Storage & S3/R2** | `lyn.Storage` | `LocalDisk` (HMAC temp URLs) + pure-Python AWS SigV4 `S3Disk` (`put`, `get`, `list`, `delete`, `signed_url`), `file.store()` |
| **Mailer** | `lyn.Mail` | `.lynpy` component HTML emails (`deliver_component`), `ArrayDriver`, `LogDriver`, stdlib `smtplib` `SmtpDriver`, `HttpApiDriver` (Resend, Postmark, Mailgun), `Mail.queue()` |
| **Auth & Security** | `lyn.Auth`, `lyn.Permissions` | `hashlib.pbkdf2_hmac` passwords, HMAC-SHA256 signed sessions, `Auth.attempt()`, Bearer tokens, CSRF, sign-in with GitHub, Google, Discord, Microsoft and OpenID Connect (`OAuth`), named middleware, session/CORS/security middlewares, granular RBAC (`Auth.can` delegation) |
| **Admin Console & RBAC** | `lyn.Admin`, `lyn.Permissions` | Built-in `/_lyn/admin` (9 typed renderers, CSV Import/Export, Login + Localhost Admin Picker, SVG-only icons, fixed 9-guide Docs dock, Access Control tab) & Permission Objects (`<div permission="key">`, `isAllowed`/`is_allowed`, Roles & User Groups) |
| **Realtime & Mesh** | `LiveHub`, `Events`, `Service` | Multiplexed ETag 304 + SSE `live()` across processes (`Live.use_database()`, `use_redis()`), Domain Events, HMAC-signed microservice RPCs & `--split` |
| **DX & Frameworks** | `Studio`, `HMR`, `LspServer`, `AppTester` | State-preserving HMR (`/_lyn/hmr` SSE push + JSON poll fallback, CSS hot-swap, compile error overlay, off in prod), Lyn Studio (`/_lyn/studio`), LSP 3.17 (`lynpy lsp`), `AppTester` with a headless browser, native **WSGI**, **ASGI**, **FastAPI**, **Flask**, and **Django** |

## Application Admin Console (`/_lyn/admin`) & Granular RBAC

Lyn Python ships a built-in, zero-dependency **Application Admin Console** at `/_lyn/admin` for both development and production, paired with a **Granular RBAC** engine:

- **9 typed renderers**: `Admin.STATS`, `Admin.TABLE`, `Admin.CHART`, `Admin.LOG`, `Admin.DETAIL`, `Admin.FORM`, `Admin.IMPORT`, `Admin.ACTION`, and `Admin.CUSTOM` — auto-discovered by convention or configured via `@admin(...)` and `Admin.register(...)`.
- **CSV Import & Export**: drag-and-drop CSV uploader, Paste CSV live preview, Download Template CSV, and paired Export/Import CSV table toolbars.
- **Built-in Login & Localhost Admin Picker**: rate-limited login (`/_lyn/admin/login`), signed `HttpOnly` cookies, fail-closed production security, and one-click localhost dev sign-in for admin-role accounts.
- **SVG-only UI & Built-in Docs**: 23 built-in SVG icons (zero emojis), a fixed bottom 9-guide `Documentation` dock on every tab, and contextual `Tab Docs` guides.
- **Access Control tab & Permission Objects**: declare permissions directly in `.lynpy` JSX (`<div permission="tasks.delete">`, `<BillingPanel permission="billing.view" />`), on components/endpoints (`@permission("analytics.view")`), or in code (`isAllowed("tasks.create")` / `is_allowed("tasks.create")`), then manage **Roles** and **User Groups** in `/_lyn/admin#rbac`.

See the full [Admin Console (`/_lyn/admin`) & Granular RBAC](docs/admin.md) guide.

## Documentation

For AI coding assistants and LLMs, see [llms.txt](llms.txt).

### Getting Started
- [Getting Started, Config & `.env`](docs/getting-started.md)
- [Project Structure & `lyn.json` (the layout every Lyn port shares; upgrading)](docs/project-structure.md)
- [Common Snippets & Cookbook](docs/snippets.md)
- [CLI Commands & Scaffolding](docs/cli.md)

### Frontend & UI
- [Components, State, `call()` & Drag-and-Drop](docs/components.md)
- [Built-in UI Components: DataTable, Pagination, VirtualList, CrudPanel](docs/ui-components.md)
- [Pages, Layouts, Dynamic Routes & SPA Nav](docs/pages.md)
- [Shared Context, Reactive `Page` & `z_index`](docs/context.md)
- [Python Functions in the Browser (`__pe.py`)](docs/browser-stdlib.md)

### Backend & Data
- [JSON Endpoints, Validation & Middleware](docs/endpoints.md)
- [Database, Query Builder, Models & Migrations](docs/database.md)
- [Cache & Zero-Dep Redis Driver](docs/cache.md)
- [File Uploads, Local Disk & S3/R2 Storage](docs/uploads-and-storage.md)
- [Mailer & Component HTML Emails](docs/mail.md)
- [Auth, Signed Sessions, CSRF & OAuth 2.0](docs/auth-and-middleware.md)
- [Admin Console (/_lyn/admin) & Granular RBAC](docs/admin.md)

### Realtime & Scale
- [Realtime `live()` Subscriptions & LiveHub](docs/live.md)
- [Durable Job Queue, Live `job_progress()` & Cron Scheduler](docs/queue-and-schedule.md)
- [Microservices (`--split`) & Frameworks](docs/microservices.md)
- [WSGI, ASGI, FastAPI, Flask & Django Guide](docs/wsgi-asgi-frameworks.md)

### Developer Experience
- [Lyn Studio, HMR, LSP 3.17 & `AppTester`](docs/studio-lsp-testing.md)

Lyn Python is MIT licensed.
