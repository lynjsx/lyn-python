# Lyn Python (`.lynpy`)

> **Zero-dependency full-stack JSX-in-Python framework (`v0.2.0`)** — part of the [LynJSX](https://lynjsx.com) family alongside **Lyn PHP** (`.lyn`), **Lyn Rails** (`.lynr`), **Lyn Go** (`.lyng`), and **Lyn Perl** (`.lynp`).

Write server-rendered HTML, reactive browser islands, HTML5 Drag-and-Drop, realtime `live()` subscriptions, durable job queues with live progress, native SQLite3 / DB-API queries, S3/R2 uploads, and component HTML emails **directly in modern Python 3.10+** — compiled natively with Python's built-in `ast` module, with **0 external PyPI dependencies** and **0 bytes of JS** on static pages.

```python
# ui/pages/index.lynpy
def save_note(text: str):
    clean = validate({"text": text}, {"text": "required|min:2|max:140"})
    return Note.create({"body": clean["text"]})

def Notes():
    notes = live("notes", Note.all())
    draft = state("")
    Page.title(f"Notes ({len(notes)})")

    def add_note():
        notes = save_note(draft)
        draft = ""

    return (
        <section>
            <input value={draft} onInput={lambda e: (draft := e.target.value)} />
            <button onClick={add_note}>Add</button>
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
- **Direct Server Functions (RPC) with Zero `async`/`await`.** Calling a lowercase Python function from an event handler automatically emits an async RPC (`POST /_lyn/rpc`) with typed argument coercion, CSRF checks, `@auth` guards, `@rate_limit`, and `@service` offload.

## Quickstart

Requires **Python 3.10+** (zero PyPI dependencies, Node.js is not required at runtime).

```bash
# Install editable or from PyPI
pip install lyn-python

# Scaffold a new project
lynpy new my-app
cd my-app

# Start the dev server with hot reload & Lyn Studio (http://127.0.0.1:8080/_lyn/studio)
lynpy serve
```

## Full-Stack Batteries (0 PyPI Runtime Dependencies)

| Layer | Built-in Module | Highlights |
| --- | --- | --- |
| **UI & Islands** | `Compiler` + `BrowserRuntime` | Built-in `ast` parser, 0 B JS when static, zero `async`/`await`, tree-shaken `__pe.py`, comprehensions, f-strings, HTML5 DnD, reactive `Page.*`, `z_index` |
| **UI Components** | `lyn.ui.UiKit` | Built-in `DataTable`, `Pagination`, `VirtualList`, `CrudPanel` (`lynpy ui:add`), shareable `.lyn-ui.json` bundles (`ui:export`, `ui:install`) |
| **Config & `.env`** | `lyn.Env` | Zero-dep `.env` loader (`Env.load`, `Env.get`, `Env.int`, `Env.float`, `Env.bool`, `Env.require`) |
| **Database & ORM** | `lyn.Db` | Native stdlib `sqlite3` + pluggable DB-API 2.0 (PostgreSQL/MySQL), lazy `Db.register`, opt-in WAL, `Query`, `Model` with `live_channel`, `Migrator` |
| **Cache & Redis** | `lyn.Cache` | `MemoryStore`, `FileStore`, and pure-Python TCP RESP2 `RedisStore` (`remember`, `increment`, TTL) |
| **Durable Queue** | `lyn.Queue` | Retries + exponential backoff, `unique_key` dedup, dead-letter recovery, live `job.progress(pct, msg)` → `live(f"job:{id}", job_progress(id))` |
| **Cron Scheduler** | `lyn.Schedule` | 5-field cron matcher (`every_minute`, `hourly`, `daily_at`, `weekly`, `lynpy schedule:run`) |
| **Storage & S3/R2** | `lyn.Storage` | `LocalDisk` (HMAC temp URLs) + pure-Python AWS SigV4 `S3Disk` (`put`, `get`, `delete`, `signed_url`) |
| **Mailer** | `lyn.Mail` | `.lynpy` component HTML emails (`deliver_component`), `ArrayDriver`, `LogDriver`, stdlib `smtplib` `SmtpDriver` |
| **Auth & Security** | `lyn.Auth` | `hashlib.pbkdf2_hmac` passwords, HMAC-SHA256 signed sessions, CSRF, OAuth 2.0 PKCE S256, session/CORS/security middlewares |
| **Realtime & Mesh** | `LiveHub`, `Events`, `Service` | Multiplexed ETag 304 + SSE `live()`, Domain Events, HMAC-signed microservice RPCs & `--split` |
| **DX & Frameworks** | `Studio`, `LspServer`, `AppTester` | Unified Lyn Studio (`/_lyn/studio`), LSP 3.17 (`lynpy lsp`), `AppTester`, native **WSGI**, **ASGI**, **FastAPI**, **Flask**, and **Django** |

## Documentation

### Getting Started
- [Getting Started, Config & `.env`](docs/getting-started.md)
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

### Realtime & Scale
- [Realtime `live()` Subscriptions & LiveHub](docs/live.md)
- [Durable Job Queue, Live `job_progress()` & Cron Scheduler](docs/queue-and-schedule.md)
- [Microservices (`--split`) & Frameworks](docs/microservices.md)
- [WSGI, ASGI, FastAPI, Flask & Django Guide](docs/wsgi-asgi-frameworks.md)

### Developer Experience
- [Lyn Studio, LSP 3.17 & `AppTester`](docs/studio-lsp-testing.md)

Lyn Python is MIT licensed.
