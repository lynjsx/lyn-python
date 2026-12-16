# Getting Started, Config & `.env`

`lyn-python` requires **Python 3.10+** and has **zero external runtime dependencies**. All browser runtime files (`runtime/dist/*.js` and `runtime/dist/py.json`) ship prebuilt inside the package — Node.js is never needed in development or production.

## Installation

```bash
pip install lyn-python
```

Or from a local checkout:

```bash
pip install -e .
```

## Scaffold a New Project

```bash
lynpy new my-app
cd my-app
lynpy serve
```

Open:
- App: `http://127.0.0.1:8080/`
- Lyn Studio: `http://127.0.0.1:8080/_lyn/studio`

## Project Layout

```text
my-app/
├── lyn.json
├── bootstrap.py          # Optional startup hook (DB, Live channels, Queue handlers)
├── public/
│   └── style.css
└── ui/
    ├── api/
    │   └── endpoints.lynpy
    └── pages/
        ├── layout.lynpy
        ├── index.lynpy
        └── about.lynpy
```

## Configuration (`lyn.json`)

```json
{
  "sources": ["ui"],
  "pages": "ui/pages",
  "cache": ".lyn-cache",
  "navigation": "spa",
  "bootstrap": "bootstrap.py",
  "public": "public"
}
```

| Key | Default | Description |
| --- | --- | --- |
| `sources` | `["ui"]` | Directories scanned recursively for `*.lynpy` files |
| `pages` | `"ui/pages"` | Directory mapped to file-based GET routes (`false` disables) |
| `cache` | `".lyn-cache"` | Output directory for `lynpy cache` precompiled `.py`/`.js` |
| `navigation` | `"spa"` | `"spa"` for in-place page swaps or `"mpa"` for full page loads |
| `bootstrap` | `null` | Optional Python file executed once on startup |
| `public` | `"public"` | Directory served as static assets (dotfiles such as `.env` are never served, except `/.well-known/`) |
| `studio` | on with hot reload | Enable Lyn Studio at `studio_path`; it answers only loopback requests (see [Studio](studio-lsp-testing.md)) |
| `studio_hosts` | `[]` | Extra `Host` names Studio answers on, besides `localhost`, `127.0.0.1` and `[::1]` |
| `debug` | on with hot reload | Put real exception messages in 500 responses. Off: clients see `Internal Server Error` and the error is logged |
| `max_body_bytes` | `16777216` | Largest request body read; bigger requests get HTTP 413 |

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

Inside any `.lynpy` file, `env("KEY", default)` is available directly as a built-in helper.
