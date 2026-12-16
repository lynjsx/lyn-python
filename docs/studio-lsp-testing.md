# Lyn Studio, LSP 3.17 & `AppTester`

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
```
