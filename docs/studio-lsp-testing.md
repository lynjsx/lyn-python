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
- **Loopback-only guard:** `/_lyn/hmr` enforces the same visitor, `Host` and same-origin checks as [Lyn Studio](#lyn-studio-_lynstudio) (and strips any app-wide `Access-Control-*` headers), returning `404` to visitors elsewhere and to cross-site callers.

## Lyn Studio (`/_lyn/studio`)

Automatically enabled in development (`lynpy serve`) or via `Config.studio = True`.

Studio answers only this machine. Any other request gets a 404, as if Studio were off:

- The connection must come from this computer (`127.0.0.1` / `::1`).
- And not for a visitor of a tunnel or proxy that says who it connects for. ngrok, cloudflared and reverse proxies
  connect from `127.0.0.1` for visitors anywhere, so Studio reads whom they name (`X-Forwarded-For`, `X-Real-IP`,
  `CF-Connecting-IP`, `True-Client-IP`, `X-Client-IP`, `Forwarded`...) and refuses unless every one of those addresses is
  this computer's too, even at a name in `studio_hosts`. It also refuses when `X-Forwarded-Host` names another host than
  the one asked for, and when a header shows a proxy (`X-Forwarded-Proto`, `Via`) that gives no address. Under
  [another server](wsgi-asgi-frameworks.md#studio-and-the-admin-console-under-another-server) any such address is refused.
- The `Host` header must be `localhost`, `*.localhost`, `127.0.0.1` or `[::1]`. That stops DNS rebinding,
  where a page on another site gets its name pointed at your machine. Add other names with
  `"studio_hosts": ["dev.internal"]` in `lyn.json`.
- Studio's API calls must carry `X-Lyn-Studio: 1`, and POSTs must be JSON. Other websites can't send either
  without a CORS preflight, which Studio never grants.

**What passes on no address opens Studio to everyone it lets in**, because nothing tells its visitors from you. Never put
these in front of a development server that others can reach:

- a raw TCP forward that ends at this computer: `ssh -R`, `ngrok tcp`, or a port forwarded in a router to one of these;
- a proxy that isn't set to pass the address on, such as nginx with only `proxy_pass`.

A proxy on your own computer needs these lines. (Apache passes the address on by itself; add `ProxyPreserveHost On`.)

```nginx
proxy_set_header Host $host;
proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
```

So `lynpy serve --host 0.0.0.0` (in Docker, say) serves the app to the network but not Studio. To use Studio on a
remote machine, bring its port to your own computer (`ssh -L 8080:127.0.0.1:8080 ...`) and open
`http://localhost:8080/_lyn/studio`.

Lyn Studio shares the unified LynJSX dashboard layout with dark/light theme support:

- **Overview & Environment**: Python runtime version, `.lynpy` file counts, static vs interactive component counts, and the values loaded from `.env` files with `Env.load` plus the `LYN_*` / `PYTHON*` / `FLASK_*` / `DJANGO_*` environment variables. The value of a sensitive key (any name containing `SECRET`, `TOKEN`, `PASS`, `KEY`, `AUTH`, `URL`, `SALT`, ...) arrives with its middle hidden (`sk_l••••••••3f9a`; values under 8 characters are hidden whole). For a value from a `.env` file, **Unmask** shows the full value and **Copy** copies it; both fetch it then from `POST /_lyn/studio/api/env/reveal`, which only Studio's own page can call (`POST`, `X-Lyn-Studio: 1`, JSON, same-site) and which only gives values loaded from `.env` files, never the process environment. A secret set only in the process environment stays masked.
- **Routes & Interactive RPC Playground**: Inspect pages, JSON endpoints, and invoke any registered Python Server Function with JSON arguments directly from the browser.
- **Components**: the component graph (see [below](#the-components-tab-the-component-graph)).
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

### The Components tab: the component graph

- Every component of the project as a box: pages (with their route), layouts and components, in columns from the
  pages to what they render.
- **Renders**: an arrow from a component to each component it uses, labelled with the props it passes
  (`title, count, children`). Tags inside `{...}` count too (`{[<Card title={t} /> for t in tags]}`). A layout's
  dashed arrow points to the pages it wraps (each folder's `Layout` in `ui/pages`, outermost first).
- **Contexts**: shared state (`cart = context("cart", [])`) as round boxes. An orange arrow goes from each component
  that writes a context (a handler assigns it, `cart := cart + [sku]`, or changes it in place, `cart.append(sku)`), a
  dotted one to each component that only reads it. Server code that fills a context with `ContextStore.write("cart", ...)`
  writes it too: a component, a function of a `.lynpy` file, or middleware in the bootstrap file (listed by its file).
- Click a box for its details: the props with their annotations and defaults, what it renders and with which props, who
  renders it (and a required prop they leave out), the layouts around it, and its contexts. Clicking a context lists
  who writes and who reads it.
- The list on the left filters by name, route or file; scroll to zoom and drag to move. Components that nothing
  renders, and files that couldn't be read, are listed when nothing is selected. Studio opens while a file doesn't
  compile: the graph lists that file and draws the rest.
- `GET /_lyn/studio/api/graph` answers the same data as JSON: `{components: [{id, name, file, line, kind, route,
  layouts, props: [{name, type, required, default}], renders: [{component, tag, props, line}], contexts: [{id, key,
  kind, access, variable}]}], contexts: [{id, key, kind, default, readers, writers}], problems: [{file, line,
  message}]}`. A component's `id` is its file and name (`ui/pages/index.lynpy:Index`), as each folder may have its
  own `Index` and `Layout`; `type` is the parameter's annotation as written. Every Lyn port answers in this shape and
  draws it with the same view.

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

### What a demo can do on your machine

The demo of an online component is a stranger's Python code, and it runs on your machine when you click **Run demo**. It
runs in a process of its own, in an empty temporary folder, for at most 10 seconds, without your app's environment
variables. Python alone can't confine Python code, so the system has to, and where it can't, the demo isn't run:

| | Network, other programs, writing files | Reading your files |
| --- | --- | --- |
| **macOS** | refused by the system (`sandbox-exec`) | refused by the system, but for Python, Lyn, and the system's own files |
| **Linux** 5.13 or later, on x86-64 or ARM64 | refused by the kernel (seccomp) | refused by the kernel (Landlock), but for Python, Lyn, and the system's own files |
| **Windows**, other Linux systems, and containers that allow neither | the demo isn't run | the demo isn't run |

Names of files, their size and their dates aren't secret on any of them. (`cat /sys/kernel/security/lsm` says whether a
Linux has `landlock`.)

The page of a demo is shown in a sandboxed frame with an origin of its own (`Content-Security-Policy: sandbox
allow-scripts`), so its JavaScript can't call Studio or your app, but it can reach the web. Look at the **Source** of a
component from a repository you don't know before you run its demo, and before you install it: an installed component is
part of your app, with all that your app may do.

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
- Real-time JSX + Python `ast` diagnostics on `didOpen` and `didChange`, for the text in the editor
- What Python itself says about the module the file compiles to, at the `.lynpy` line: syntax `compile()` rejects
  (`'return' outside function`, a `nonlocal` with no binding...), its `SyntaxWarning`s as warnings, and every name
  that nothing defines (`name 'nosuchvar' is not defined`), checked like pyflakes does: builtins, imports, the
  file's own functions and constants, and the helpers Lyn gives every file count as defined. A star import of
  another module (`from models import *`) turns the name check off for that file.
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
