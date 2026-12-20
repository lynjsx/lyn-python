# Lyn Studio, HMR, LSP 3.17 & `AppTester`

## Hot Module Replacement (`/_lyn/hmr`)

Enabled automatically by `lynpy serve` (disable with `--no-hot`) or programmatically in development via `app.hot()` / `App.from_config(..., hot=True)`.

### How it works

1. **Page metadata & runtime scripts:** in dev mode, rendered HTML emits `<meta name="lyn-hmr" content="/_lyn/hmr">` in `<head>`, loads `lyn.js`, `nav.js`, and `hmr.js` in order with `data-lyn-runtime`, and tags the inline component/helper bundle with `data-lyn-components`.
2. **State-preserving swaps:** when `.lynpy` files (or `lyn.json`, `bootstrap.py`, and `.py` files under project root, `ui/`, or `app/`) change, `hmr.js` fetches the updated page, matches interactive islands by component and position, preserves existing `state()` values (whenever the value's type/shape matches), keeps shared `context()` and scroll position, re-registers updated components from `script[data-lyn-components]`, and re-hydrates in place.
3. **CSS-only hot-swap:** when only `.css` files under `public/` change, `hmr.js` cache-busts same-origin `<link rel="stylesheet">` tags (`?lyn-hmr=<timestamp>`) without reloading the page or touching island state.
4. **Compile error overlay & instant recovery:** `/_lyn/hmr` computes a stat-only fingerprint (`(relpath, mtime_ns, size)` via SHA-1, skipping `.lyn-cache`, `__pycache__`, `data`, and `.git`) and **never compiles** `.lynpy` files. If you save a file with a JSX or Python syntax error:
   - `/_lyn/hmr` still returns HTTP `200` with a new `code` hash.
   - `GET /` returns HTTP `500` HTML (`<title>Lyn error</title><pre>Compile error: ...</pre>`) and leaves cached file timestamps unpoisoned.
   - `hmr.js` displays the error banner over the live page; the moment you save the fix, the page recompiles, dismisses the overlay, and hot-swaps automatically.
5. **SSE push + JSON poll fallback:**
   - Under `DevServer` (`lynpy serve`), `GET /_lyn/hmr` with `Accept: text/event-stream` streams Server-Sent Events (`data: {"code":"...","css":"...","version":"..."}\n\n`), pushing immediately on connect and within ~150 ms of any file change.
   - Under WSGI/ASGI servers (Gunicorn, Uvicorn, Flask, FastAPI, Django) or any client without `Accept: text/event-stream`, `GET /_lyn/hmr` returns JSON `{"code": "...", "css": "...", "version": "..."}` with `Cache-Control: no-store`, and `hmr.js` falls back seamlessly to polling every 500 ms.
   - Inspect the active mode in the browser console with `window.__lyn.hmrMode()` (`'push'` or `'poll'`) or listen to `document.addEventListener('lyn:hot', (e) => console.log(e.detail))`.

### Production disablement & loopback security

- **Always off in production:** when `LYN_ENV=production` or `APP_ENV=production` (or `Config.hot_reload` is `False`), `<meta name="lyn-hmr">` and `hmr.js` are omitted, `GET /_lyn/hmr` returns `404`, and static MPA pages ship **0 bytes of JavaScript**.
- **Loopback-only guard:** `/_lyn/hmr` enforces the same loopback, `Host`, no-proxy-header, and same-origin checks as Lyn Studio (and strips any app-wide `Access-Control-*` headers), returning `404` to non-loopback or cross-site callers.

## Debug in VS Code

`lynpy new` writes a `.vscode/` folder, so you can click in the margin of a `.lynpy` file and stop there. Pick an option in
the **Run and Debug** view:

| Option | What it does | Address |
| --- | --- | --- |
| **Lyn: full stack (server + browser)** | Runs the app under the Python debugger, then opens Chrome. Stops in component bodies, server functions and event handlers | `http://127.0.0.1:8090` |
| **Lyn: server only** | Runs the app under the Python debugger. Stops in component bodies and server functions | `http://127.0.0.1:8090` |
| **Lyn: browser only** | Starts `lynpy serve`, or uses the one that runs already, and opens Chrome. Stops in event handlers | `http://127.0.0.1:8080` |

The first two use port 8090, so they don't clash with a `lynpy serve` you have open. They need the **Python** extension, and the
selected interpreter must be one that has `lyn` installed. The browser options need Chrome.

- A breakpoint in an event handler, or in a helper function that browser code calls, stops in the browser. Anywhere else it stops on
  the server, while the page renders or the server function runs.
- A derived local (`level = "high"`) is compiled into an expression. Its line stops on the server, not in the browser.
- If Chrome's DevTools are open as well, both stop at the same breakpoint. Close DevTools, or continue in both.
- Pages of the dev server carry the source maps for this. They name the `.lynpy` file by its path and hold none of its text, so DevTools
  alone can't show it: the editor can. Pages without hot reload (`--no-hot`, production) have no source maps.

`"debug.allowBreakpointsEverywhere"` in `settings.json` lets you set breakpoints in `.lynpy` files.

For a project that has no `.vscode` folder yet, run `lynpy new .` in it (files that are there already are kept, but it also writes the
starter pages you don't have), or add these three files. `.vscode/launch.json`:

```json
{
  "version": "0.2.0",
  "configurations": [
    {
      "name": "Lyn: full stack (server + browser)",
      "type": "debugpy",
      "request": "launch",
      "module": "lyn",
      "args": [
        "serve",
        "--port",
        "8090"
      ],
      "cwd": "${workspaceFolder}",
      "console": "integratedTerminal",
      "serverReadyAction": {
        "pattern": "lyn-python dev server listening on (https?://\\S+)",
        "action": "startDebugging",
        "name": "Lyn: browser for full stack"
      }
    },
    {
      "name": "Lyn: server only",
      "type": "debugpy",
      "request": "launch",
      "module": "lyn",
      "args": [
        "serve",
        "--port",
        "8090"
      ],
      "cwd": "${workspaceFolder}",
      "console": "integratedTerminal"
    },
    {
      "name": "Lyn: browser only",
      "type": "chrome",
      "request": "launch",
      "webRoot": "${workspaceFolder}",
      "skipFiles": [
        "**/_lyn/**"
      ],
      "url": "http://127.0.0.1:8080",
      "preLaunchTask": "lynpy serve"
    },
    {
      "name": "Lyn: browser for full stack",
      "type": "chrome",
      "request": "launch",
      "webRoot": "${workspaceFolder}",
      "skipFiles": [
        "**/_lyn/**"
      ],
      "url": "http://127.0.0.1:8090",
      "presentation": {
        "hidden": true
      }
    }
  ]
}
```

`.vscode/tasks.json`:

```json
{
  "version": "2.0.0",
  "tasks": [
    {
      "label": "lynpy serve",
      "type": "shell",
      "command": "lynpy serve --reuse",
      "options": {
        "cwd": "${workspaceFolder}"
      },
      "isBackground": true,
      "problemMatcher": {
        "owner": "lyn",
        "pattern": {
          "regexp": "^(__lyn_none__)(\\d+)(.*)$",
          "file": 1,
          "line": 2,
          "message": 3
        },
        "background": {
          "activeOnStart": true,
          "beginsPattern": "^__lyn_none__$",
          "endsPattern": "lyn-python dev server (listening|already running) on"
        }
      }
    }
  ]
}
```

`.vscode/settings.json`:

```json
{
  "debug.allowBreakpointsEverywhere": true
}
```

## Lyn Studio (`/_lyn/studio`)

Automatically enabled in development (`lynpy serve`) or via `Config.studio = True`.

Studio answers only this machine. Any other request gets a 404, as if Studio were off:

- The client must be loopback (`127.0.0.1` / `::1`), and the request must not have come through a proxy
  (`Forwarded`, `X-Forwarded-For`, `X-Forwarded-Host` or `X-Real-IP` set).
- The `Host` header must be `localhost`, `*.localhost`, `127.0.0.1` or `[::1]`. That stops DNS rebinding,
  where a page on another site gets its name pointed at your machine. Add other names with
  `"studio_hosts": ["dev.internal"]` in `lyn.json`.
- Studio's API calls must carry `X-Lyn-Studio: 1`, and POSTs must be JSON. Other websites can't send either
  without a CORS preflight, which Studio never grants.

So `lynpy serve --host 0.0.0.0` (in Docker, say) serves the app to the network but not Studio. Open Studio
from the machine itself, or forward the port over SSH.

Lyn Studio shares the unified LynJSX dashboard layout with dark/light theme support:

- **Overview & Redacted ENV**: Python runtime version, `.lynpy` file counts, static vs interactive component counts, and secret-redacted (any name containing `SECRET`, `TOKEN`, `PASS`, `KEY`, `AUTH`, `URL`, `SALT`, ...) `LYN_*` / `PYTHON*` / `FLASK_*` / `DJANGO_*` environment variables.
- **Routes & Interactive RPC Playground**: Inspect pages, JSON endpoints, and invoke any registered Python Server Function with JSON arguments directly from the browser.
- **Realtime Live Hub Monitor**: View authorized channel patterns, cursor position, recent events, and broadcast test notifications.
- **Jobs & Queue Monitor**: Live counts of queued, running, completed, and failed jobs with percent progress.
- **Database**: every connection's tables and their rows (columns that look like a password, token or secret are masked), and the
  migrations, with a button that runs the pending ones.
- **Live Request Profiler**: Recent HTTP/RPC requests with status codes and millisecond durations.
- **Compiler Diagnostics (`lynpy check`)**: Per-file emitted JS byte sizes, runtime modules, and tree-shaken `__pe.py` helpers.
- **UI Kit**: the built-in components (DataTable, Pagination, VirtualList, CrudPanel) with source and live demos,
  the **Online Explorer** for component libraries on GitHub (default
  [lynjsx/python-components](https://github.com/lynjsx/python-components)), bundle export and install, and the
  `lyn-ui.lock.json` status. See [Built-in & Shareable UI Components](ui-components.md#4-the-ui-kit-tab-in-lyn-studio).
- **Topbar `Admin` Link**: click **Admin** in the Studio topbar to open `/_lyn/admin` (the Application Admin Console) directly.

### Trying a component in the UI Kit tab

1. Run `lynpy serve` in your app, and open `http://127.0.0.1:8080/_lyn/studio`.
2. Click **UI Kit** in the top bar. The **Built-in UI Kit** lists four components.
3. Click **Demo** on DataTable: a working table appears in a frame. Search, sort and tick rows in it.
4. Click **+ Add to Project**. Studio writes `ui/components/DataTable.lynpy`, and every page can now use
   `<DataTable ... />`.
5. Click **Online Explorer** in the sidebar to see the same components, and community ones, from GitHub. Their
   **+ Install** also records what you installed in `lyn-ui.lock.json`.

Demos run component code on your machine, in a throwaway project, and are shown in a sandboxed frame that can't
reach Studio. Online demos only run when you click **Run demo**.

## Application Admin Console (`/_lyn/admin`)

While Lyn Studio (`/_lyn/studio`) is a loopback-only development tool, **Lyn Admin (`/_lyn/admin`)** is a built-in application admin portal designed for **both development and production** (fail-closed in production unless `ability`, `guard`, `authenticate`, or `LYN_ADMIN_PASSWORD` / `LYN_ADMIN_PASSWORD_HASH` is configured).

- **Discovery & 9 Typed Renderers**: Auto-discovers admin routes/RPCs by convention or explicit `@admin(...)` / `Admin.register(...)` declarations and renders `Admin.STATS`, `Admin.TABLE`, `Admin.CHART`, `Admin.LOG`, `Admin.DETAIL`, `Admin.FORM`, `Admin.IMPORT`, `Admin.ACTION`, and `Admin.CUSTOM` panels.
- **CSV Import & Export**: Paired table CSV exports with drag-and-drop CSV uploads, Paste CSV previews, and downloadable CSV templates.
- **Auth & Localhost Dev Picker**: Built-in rate-limited login (`/_lyn/admin/login`), signed `HttpOnly` session cookies, and a development-only localhost quick admin sign-in picker for admin-role accounts.
- **Access Control & Built-in Docs**: Manage Granular RBAC Roles, User Groups, and discovered `.lynpy` Permission Objects in the **Access Control** tab (`/_lyn/admin#rbac`), complete with SVG-only icons, a fixed bottom 9-guide `Documentation` dock on every tab, and contextual `Tab Docs` panels.

See [Admin Console (/_lyn/admin) & Granular RBAC](admin.md) for the full configuration and RBAC reference.

## Built-in LSP 3.17 Server (`lynpy lsp`)

Start the stdio language server from VS Code, Neovim, Zed, Helix, or PyCharm:

```bash
lynpy lsp
```

Capabilities:
- Real-time JSX + Python `ast` diagnostics on `didOpen` and `didChange`
- `documentSymbol` for components (static vs interactive), server RPCs, endpoints, and pure helpers
- `completion` for `state`, `context`, `live`, `call`, `navigate`, `Page.*`, `z_index*`, `validate`, `@route`, `@auth`, `@admin`, `@permission`, `is_allowed`, `isAllowed`, `@rate_limit`, `@service`
- `hover` Markdown documentation

## Built-in HTTP, RPC & Multipart Testing (`AppTester`)

Test pages, JSON endpoints, authenticated RPCs, and multipart file uploads directly in `unittest` or `pytest` with zero external HTTP libraries:

```python
from lyn import AppTester

tester = AppTester.from_config("examples/taskboard")

# Page SSR & static 0-JS check
tester.get("/").assert_ok().assert_see("Python TaskBoard")
tester.get("/about").assert_ok().assert_dont_see("data-pe-id")

# Server RPC call
tester.rpc("create_task", ["Ship lynpy", "high"]).assert_ok().assert_json_path("ok", True)

# Authenticated RPC
tester.acting_as({"id": 1, "role": "admin"}).rpc("admin_action").assert_ok()

# Multipart upload
tester.post_multipart(
    "/api/upload",
    files={"file": {"filename": "note.txt", "content_type": "text/plain", "content": b"hello"}},
).assert_ok().assert_json_path("filename", "note.txt")

# Forms, JSON bodies of other methods
tester.post("/login", {"email": "ada@example.com", "password": "correct horse"}).assert_status(302)
tester.put_json("/api/tasks/1", {"title": "Ship it"}).assert_ok()
```

### Live events

```python
with tester.assert_live("tasks"):
    tester.rpc("create_task", ["Ship lynpy", "high"]).assert_ok()

with tester.assert_no_live("tasks"):
    tester.rpc("create_task", ["", "high"])
```

### Pages in a headless browser (`tester.browser()`)

```python
with tester.browser("/") as page:
    page.fill("[name=title]", "Ship lynpy").click("Add")
    page.assert_text("ul li", "Ship lynpy")
    page.click("a[href='/about']").assert_path("/about").back()
    page.assert_no_errors()
```

```python
tester.acting_as({"id": 1}).rpc("create_task", ["From elsewhere", "low"])
page.live().assert_see("From elsewhere")     # the page's live() channels
page.find("[name=title]").value
page.select("[name=state]", "open").check("[name=done]").submit("form").press("input", "Enter")
```

It runs the page's real JavaScript with a small fake DOM, in [Node.js](https://nodejs.org) (only these tests need it).
There is no layout and no CSS: for what a page looks like, use a real browser.
