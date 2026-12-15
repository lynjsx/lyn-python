# Lyn Studio, LSP 3.17 & `AppTester`

## Lyn Studio (`/_lyn/studio`)

Automatically enabled in development (`lynpy serve`) or via `Config.studio = True`. Lyn Studio shares the unified LynJSX dashboard layout with dark/light theme support:

- **Overview & Redacted ENV**: Python runtime version, `.lynpy` file counts, static vs interactive component counts, and secret-redacted `LYN_*` / `PYTHON*` / `FLASK_*` / `DJANGO_*` environment variables.
- **Routes & Interactive RPC Playground**: Inspect pages, JSON endpoints, and invoke any registered Python Server Function with JSON arguments directly from the browser.
- **Realtime Live Hub Monitor**: View authorized channel patterns, cursor position, recent events, and broadcast test notifications.
- **Jobs & Queue Monitor**: Live counts of queued, running, completed, and failed jobs with percent progress.
- **Live Request Profiler**: Recent HTTP/RPC requests with status codes and millisecond durations.
- **Compiler Diagnostics (`lynpy check`)**: Per-file emitted JS byte sizes, runtime modules, and tree-shaken `__pe.py` helpers.

## Built-in LSP 3.17 Server (`lynpy lsp`)

Start the stdio language server from VS Code, Neovim, Zed, Helix, or PyCharm:

```bash
lynpy lsp
```

Capabilities:
- Real-time JSX + Python `ast` diagnostics on `didOpen` and `didChange`
- `documentSymbol` for components (static vs interactive), server RPCs, endpoints, and pure helpers
- `completion` for `state`, `context`, `live`, `call`, `navigate`, `Page.*`, `z_index*`, `validate`, `@route`, `@auth`, `@rate_limit`, `@service`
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
