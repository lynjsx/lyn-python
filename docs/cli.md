# CLI Commands & Scaffolding (`lynpy`)

The `lynpy` executable handles scaffolding, live development, static checking, route inspection, precompilation, background queues, cron schedules, and LSP 3.17.

## Command Reference

| Command | Purpose |
| --- | --- |
| `lynpy new <dir>` | Scaffold a new `.lynpy` project with layout, interactive home page, static page, and CSS. Files already there are kept |
| `lynpy serve [dir] [--port 8080] [--host 127.0.0.1] [--no-hot] [--split=ROLE]` | Start the multi-threaded dev server with state-preserving HMR and Lyn Studio |
| `lynpy check [dir] [--format=text\|json\|github]` | Compile & validate all `.lynpy` files without starting a server (ideal for CI) |
| `lynpy list [dir] [--json]` | Print discovered pages, endpoints, components, and server RPC functions |
| `lynpy compile <file.lynpy>` | Print compiled Python SSR code, emitted JS, used runtime modules, and tree-shaken `py` helpers |
| `lynpy cache [dir]` | Precompile `.lynpy` files into `.lyn-cache/compiled/` |
| `lynpy clear [dir]` | Remove `.lyn-cache/` |
| `lynpy queue:work [dir] [--once]` | Run the durable background job queue worker |
| `lynpy schedule:run [dir]` | Execute all cron tasks due for the current minute |
| `lynpy lsp` | Start the stdio Language Server Protocol (LSP 3.17) server |
| `lynpy ui:list [--json]` | List the built-in UI components: `DataTable`, `Pagination`, `VirtualList`, `CrudPanel` |
| `lynpy ui:add <Component> [dir] [--force]` | Copy a built-in component into `ui/components/` ([Built-in UI Components](ui-components.md)) |
| `lynpy ui:export <file.lynpy> [--out=...] [--name=...] [--version=...] [--author=...] [--description=...] [--tags=a,b]` | Package a component as a shareable `.lyn-ui.json` bundle (default `dist/ui/<Name>.lyn-ui.json`) |
| `lynpy ui:install <bundle.lyn-ui.json> [dir] [--force]` | Install a shared bundle into `ui/components/` after checking that it compiles |
| `lynpy version` | Print `lyn-python` and Python versions |

## Hot Module Replacement (`lynpy serve`)

`lynpy serve` enables state-preserving Hot Module Replacement (HMR) by default (pass `--no-hot` to turn it off):

- **State-preserving swaps:** editing `.lynpy` files (or `lyn.json`, `bootstrap.py`, and `.py` files in the project root, `ui/`, or `app/`) recompiles and updates open pages in place while keeping each island's `state()`, shared `context()`, and scroll position.
- **Bootstrap re-run:** saving the bootstrap file (or pointing lyn.json's `"bootstrap"` at another file) runs it again before the next request is handled. Middleware it added with `app.use()` on the previous run is removed first; channels, disks and other registrations by name are set again. If it raises, the error page shows it, and it runs again on each request until it is fixed.
- **CSS hot-swap:** editing any `.css` file in `public/` reloads only same-origin `<link rel="stylesheet">` tags without remounting islands.
- **Compile error overlay:** a JSX or Python syntax error renders an error overlay with file, line, and column over the current page without poisoning cached file timestamps; saving the fix clears the overlay and updates the page automatically.
- **SSE push + JSON poll fallback:** `DevServer` pushes fingerprint updates immediately over Server-Sent Events (`GET /_lyn/hmr` with `Accept: text/event-stream`), and automatically falls back to JSON polling (`{"code", "css", "version"}`, `Cache-Control: no-store`) under WSGI/ASGI servers.
- **Disabled in production:** when `LYN_ENV=production` / `APP_ENV=production` or `hot_reload=False`, `<meta name="lyn-hmr">` and `hmr.js` are never emitted, `/_lyn/hmr` returns `404`, and static pages ship 0 bytes of JavaScript. See [Lyn Studio, HMR, LSP & `AppTester`](studio-lsp-testing.md#hot-module-replacement-_lynhmr).

## CI Check Example (GitHub Actions)

```bash
lynpy check --format=github
```

On any JSX or Python syntax error, browser code the compiler can't translate (see [Browser stdlib](browser-stdlib.md#browser-code-never-ships-half-compiled)), or an exception while a file's module-level code runs (`NameError: name 'make_rows' is not defined (while loading the file)`, at the line of that statement), `lynpy check` exits with status `1` and emits GitHub Actions annotations (`::error file=...,line=...,col=...::...`). `lynpy serve` prints the same `file:line:col: message` and exits with status `1` when a file has one at startup; once it runs, a file that breaks shows the error page until it is fixed.

## Inspecting Zero-JS vs Interactive Output

```bash
lynpy compile ui/pages/about.lynpy
# === JS (modules: ; py: ) ===
# (0 bytes — static component)
```
