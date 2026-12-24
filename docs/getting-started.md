# Getting Started, Config & `.env`

`lyn-python` requires **Python 3.10+** and has **zero external runtime dependencies**. All browser runtime files (`runtime/dist/*.js` and `runtime/dist/py.json`) ship prebuilt inside the package — Node.js is never needed in development or production.

## What your machine needs

Python 3.10 or newer with `venv` and `pip`, and `git`:

```bash
sudo apt install python3 python3-venv git     # Ubuntu, Debian
brew install python git                       # macOS
```

Older systems (Ubuntu 20.04, Debian 11): get a newer Python from [uv](https://docs.astral.sh/uv/) (`uv python install 3.13`) or
[pyenv](https://github.com/pyenv/pyenv).

## Installation

Lyn is released on GitHub, not on PyPI. Ubuntu, Debian and Homebrew refuse `pip install` outside a virtual environment
(`externally-managed-environment`), so make one:

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install "git+https://github.com/lynjsx/lyn-python@v0.8.0"
```

The environment is on in this terminal. In a new one, run `. .venv/bin/activate` again, in the same folder. Or install the command
for all your folders with [pipx](https://pipx.pypa.io) (`sudo apt install pipx`, `brew install pipx`; `pipx ensurepath` puts it on
your `PATH`):

```bash
pipx install "git+https://github.com/lynjsx/lyn-python@v0.8.0"
```

To update, run the same command with the number of the [latest release](https://github.com/lynjsx/lyn-python/releases) (pipx: with
`--force`), and restart your servers.

Or from a local checkout, in a virtual environment: `pip install -e .`

## Create and run your first app

```bash
lynpy new my-app
cd my-app
lynpy migrate
lynpy serve
```

`lynpy new` prints these steps too. The app has sign-up (`/register`), sign-in (`/login`), sign-out and a `/dashboard`. Other
starters: `--minimal` (one page), `--api` (JSON endpoints and no pages) and `--saas` (also `/projects`, where people see and
change their own only, and `/settings`).

Open:
- App: `http://127.0.0.1:8080/` (with state-preserving HMR over SSE push, CSS hot-swap, and compile-error overlay — pass `--no-hot` to disable)
- Lyn Studio: `http://127.0.0.1:8080/_lyn/studio`
- Lyn Admin: `http://127.0.0.1:8080/_lyn/admin`

## Your first page

This page keeps notes, and every open browser sees a new one. The command makes the table `notes`, and a page at `/notes` to edit
it (for who is signed in). Write the code over `ui/pages/index.lynpy`:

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

`keep_note()` runs on the server, and `add()` in the browser: calling the one from the other is the request. The open pages of
other visitors show the new note, because writing to the table `notes` is an event of the channel `notes` ([Realtime](live.md)).

> **Production safety:** Hot Module Replacement (`/_lyn/hmr`, `<meta name="lyn-hmr">`, `hmr.js`), Lyn Studio, and debug error messages are automatically disabled whenever `LYN_ENV`, else `APP_ENV`, is `production` or any name other than `development`, `dev`, `local`, `test` and `testing` (or when `hot_reload=False`). Static pages in production continue to ship **0 bytes of JavaScript**.
> An app that `lynpy build` built runs in production when neither variable is set, not in `.env` either; `lynpy serve` is for developing, also after a build.

## Project Layout

`lynpy new my-app` writes the layout every Lyn port uses (see [Project structure](project-structure.md)):

```text
my-app/
├── lyn.json              # the project's settings (below)
├── .env                  # APP_ENV, APP_NAME, APP_KEY (random), DB_DATABASE; never committed
├── .gitignore
├── app/
│   └── bootstrap.py      # runs first: .env, the database, auth, Live channels, Queue handlers
├── database/
│   ├── app.sqlite        # the default SQLite database (made on first use, gitignored)
│   └── migrations/       # lynpy make:migration, lynpy migrate; the users table is the first one
├── public/
│   └── style.css
└── ui/
    ├── api/
    │   └── auth.lynpy    # sign-up, sign-in, sign-out
    ├── components/
    │   └── Counter.lynpy
    └── pages/
        ├── layout.lynpy
        ├── index.lynpy, about.lynpy
        ├── register.lynpy, login.lynpy
        └── dashboard.lynpy
```

`app/` is on the import path, so pages import your modules there by name (`from shop_store import ShopStore`).

## Configuration (`lyn.json`)

```json
{
    "name": "My App",
    "sources": ["ui"],
    "pages": "ui/pages",
    "components": "ui/components",
    "public": "public",
    "cache": ".lyn-cache",
    "navigation": "spa",
    "bootstrap": "app/bootstrap.py",
    "database": "database/app.sqlite",
    "migrations": "database/migrations",
    "port": 8080
}
```

| Key | Default | Description |
| --- | --- | --- |
| `name` | none | The app's name: the title of a page that sets none, and the Admin Console's (`<name> Admin`) |
| `sources` | `["ui"]` | Directories scanned recursively for `*.lynpy` and `*.lpy` files |
| `pages` | `"ui/pages"` | Directory mapped to file-based GET routes (`false` disables) |
| `components` | `components/` in the first source folder | Where `lynpy ui:add`, `lynpy make:component`, Studio's UI kit and the generators put components |
| `extension` | `"lynpy"` | What the generators name source files, `"lynpy"` or `"lpy"`. Files of both are read ([File extensions](project-structure.md#file-extensions)) |
| `cache` | `".lyn-cache"` | Output directory for `lynpy cache` precompiled `.py`/`.js` |
| `navigation` | `"spa"` | `"spa"` for in-place page swaps or `"mpa"` for full page loads |
| `bootstrap` | `null` | Optional Python file run on startup, with `app` (the App being served: add middleware with `app.use(...)`) and `project` set. `lynpy serve` runs it again when it is saved. Its folder is on the import path. See [Auth & Middleware](auth-and-middleware.md#middleware-and-app-setup-under-lynpy-serve) |
| `database` | `null` | The default SQLite database, used when the bootstrap file connects none; opened (and made, with its folder) on the first query |
| `migrations` | `"database/migrations"` | The migrations folder: `lynpy migrate`, `lynpy make:migration`, Studio's Migrations tab |
| `port` | `8080` | The port `lynpy serve` listens on unless `--port` is given |
| `public` | `"public"` | Directory served as static assets (dotfiles such as `.env` are never served, except `/.well-known/`) |
| `studio` | on with hot reload | Enable Lyn Studio at `studio_path`; it answers only loopback requests (see [Studio](studio-lsp-testing.md)). Always off in production (`LYN_ENV` / `APP_ENV` = `production`) |
| `studio_hosts` | `[]` | Extra `Host` names Studio answers on, besides `localhost`, `127.0.0.1` and `[::1]` |
| `debug` | on with hot reload | Tell a browser on this computer what an error was ([who sees it](pages.md#errors-in-a-page)). Off: clients see `Internal Server Error` and the error is logged. Always off in production |
| `max_body_bytes` | `16777216` | Largest request body read; bigger requests get HTTP 413 |
| `max_json_bytes` | `1048576` | Largest JSON body (RPC calls, JSON endpoints); bigger ones get HTTP 413. JSON nested deeper than 64 levels is refused with a 400 (`Invalid JSON payload: nested deeper than 64 levels`; an RPC call's envelope counts 2 of them), and forms are limited to 1000 fields / parts |
| `max_live_streams` | `200` | `live()` event streams open at once in one process; more get HTTP 503 |
| `max_live_streams_per_client` | `20` | The same for one client address (an IPv6 /64 network); more get HTTP 429 |
| `security_headers` | see below | Headers added to every response that doesn't set its own: `X-Content-Type-Options: nosniff`, `X-Frame-Options: SAMEORIGIN`, `Referrer-Policy: strict-origin-when-cross-origin`, `Cross-Origin-Opener-Policy: same-origin`. Set one to `null` to leave it out (for example COOP, for an OAuth popup) |
| `hsts` | production only | `Strict-Transport-Security` on HTTPS responses: `null` sends `max-age=31536000` in production, `false` never, `true` or a value always |
| `middleware` | `[]` | Names of [middleware](endpoints.md#named-middleware-for-pages-endpoints-and-server-functions) that run around every request |
| `rpc_origins` | `[]` | Other origins (`https://app.example`) whose pages may call server functions |
| `trusted_proxies` | `LYN_TRUSTED_PROXIES` | Reverse proxies (addresses or CIDR ranges) whose `X-Forwarded-For` names the client (`Request.client_ip`, rate limits). With none, the socket peer is the client and the header is ignored |

## Environment Variables (`lyn.Env`)

Load `.env` files without `python-dotenv`:

```python
from lyn import Env

Env.load(".env")                       # does not overwrite existing os.environ keys
db_path = Env.get("DB_PATH", "app.db")
port = Env.int("PORT", 8080)
debug = Env.bool("LYN_DEBUG", False)
secret = Env.require("LYN_APP_SECRET") # raises KeyError if missing
```

A value may be in double or single quotes, and a comment may follow it: `APP_ENV="production"  # the live server`.

Inside any `.lynpy` file, `env("KEY", default)` is available directly as a built-in helper.
