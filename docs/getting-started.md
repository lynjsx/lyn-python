# Getting Started, Config & `.env`

`lyn-python` requires **Python 3.10+** and has **zero external runtime dependencies**. All browser runtime files (`runtime/dist/*.js` and `runtime/dist/py.json`) ship prebuilt inside the package — Node.js is never needed in development or production.

## Installation

Lyn is released on GitHub, not on PyPI:

```bash
pip install "git+https://github.com/lynjsx/lyn-python@v0.7.4"
```

To update, run the same command with the number of the [latest release](https://github.com/lynjsx/lyn-python/releases), and restart your servers.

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

```bash
lynpy new my-saas --preset=saas     # with a database, sign-up and sign-in (or --preset=api)
lynpy migrate my-saas
lynpy serve my-saas
```

Open:
- App: `http://127.0.0.1:8080/` (with state-preserving HMR over SSE push, CSS hot-swap, and compile-error overlay — pass `--no-hot` to disable)
- Lyn Studio: `http://127.0.0.1:8080/_lyn/studio`
- Lyn Admin: `http://127.0.0.1:8080/_lyn/admin`

> **Production safety:** Hot Module Replacement (`/_lyn/hmr`, `<meta name="lyn-hmr">`, `hmr.js`), Lyn Studio, and debug error messages are automatically disabled whenever `LYN_ENV=production` or `APP_ENV=production` (or when `hot_reload=False`). Static pages in production continue to ship **0 bytes of JavaScript**.

## Project Layout

```text
my-app/
├── lyn.json
├── bootstrap.py          # Optional startup hook (DB, Live channels, Queue handlers)
├── database/migrations/  # Optional: lynpy make:migration, lynpy migrate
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
| `bootstrap` | `null` | Optional Python file run on startup, with `app` (the App being served: add middleware with `app.use(...)`) and `project` set. `lynpy serve` runs it again when it is saved. See [Auth & Middleware](auth-and-middleware.md#middleware-and-app-setup-under-lynpy-serve) |
| `public` | `"public"` | Directory served as static assets (dotfiles such as `.env` are never served, except `/.well-known/`) |
| `studio` | on with hot reload | Enable Lyn Studio at `studio_path`; it answers only loopback requests (see [Studio](studio-lsp-testing.md)). Always off in production (`LYN_ENV` / `APP_ENV` = `production`) |
| `studio_hosts` | `[]` | Extra `Host` names Studio answers on, besides `localhost`, `127.0.0.1` and `[::1]` |
| `debug` | on with hot reload | Put real exception messages in 500 responses. Off: clients see `Internal Server Error` and the error is logged. Always off in production |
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
