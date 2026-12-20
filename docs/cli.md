# CLI Commands & Scaffolding (`lynpy`)

The `lynpy` executable handles scaffolding, live development, static checking, route inspection, precompilation, background queues, cron schedules, and LSP 3.17.

## Command Reference

| Command | Purpose |
| --- | --- |
| `lynpy new <dir> [--preset=minimal\|api\|saas]` | Make a new project, with [debugging options for VS Code](studio-lsp-testing.md#debug-in-vs-code). Files already there are kept |
| `lynpy serve [dir] [--port 8080] [--host 127.0.0.1] [--no-hot]` | Start the multi-threaded dev server with state-preserving HMR and Lyn Studio |
| `lynpy serve [dir] --reuse` | The same. When this project's dev server runs on that port already, say so and exit with status 0 (for the VS Code task) |
| `lynpy serve [dir] --split [--replicas=N] [--split-port=N]` | The same, with a process for each `@service` of the app ([Microservices](microservices.md)) |
| `lynpy serve [dir] --split=NAME` | Be the node of one service |
| `lynpy split:plan [dir] [--json]` | List the services and their functions |
| `lynpy check [dir] [--format=text\|json\|github]` | Compile & validate all `.lynpy` files without starting a server (ideal for CI) |
| `lynpy build [dir]` | Check every file, fill the cache, and write `wsgi.py` and `asgi.py` when there are none |
| `lynpy list [dir] [--json]` | Print discovered pages, endpoints, components, and server RPC functions |
| `lynpy compile <file.lynpy>` | Print compiled Python SSR code, emitted JS, used runtime modules, and tree-shaken `py` helpers |
| `lynpy cache [dir]` | Precompile `.lynpy` files into `.lyn-cache/compiled/` |
| `lynpy clear [dir]` | Remove `.lyn-cache/` |
| `lynpy make:page <name> [dir]` | Write a page: `admin/report_list` is `ui/pages/admin/report_list.lynpy` |
| `lynpy make:component <Name> [dir]`, `make:model <Name> [dir]` | Write `ui/components/<Name>.lynpy`, or `app/models/<name>.py` |
| `lynpy make:migration <name> [dir] [--sql]` | Write `database/migrations/<time>_<name>.py` (or `.sql`) |
| `lynpy make:crud <Model> [dir] [--fields=...] [--ability=NAME \| --public] [--force]` | Write a page that edits a table, behind sign-in ([Database](database.md#a-page-for-a-table)) |
| `lynpy migrate [dir]`, `migrate:rollback [dir] [--steps=N]`, `migrate:status [dir]` | Apply the migrations, undo the last batches, list them |
| `lynpy queue:work [dir] [--once]` | Run the durable background job queue worker |
| `lynpy queue:status [dir]`, `queue:failed [dir]` `[--json]` | Count the jobs, or list the failed ones |
| `lynpy queue:retry <job_id> [dir]`, `queue:retry --all [dir]` | Queue failed jobs again |
| `lynpy schedule:run [dir]` | Execute all cron tasks due for the current minute |
| `lynpy schedule:work [dir]`, `schedule:list [dir]` | Keep running and execute them every minute, or list them |
| `lynpy lsp` | Start the stdio Language Server Protocol (LSP 3.17) server |
| `lynpy ui:list [--json]` | List the built-in UI components: `DataTable`, `Pagination`, `VirtualList`, `CrudPanel` |
| `lynpy ui:add <Component> [dir] [--force]` | Copy a built-in component into `ui/components/` ([Built-in UI Components](ui-components.md)) |
| `lynpy ui:export <file.lynpy> [--out=...] [--name=...] [--version=...] [--author=...] [--description=...] [--tags=a,b]` | Package a component as a shareable `.lyn-ui.json` bundle (default `dist/ui/<Name>.lyn-ui.json`) |
| `lynpy ui:install <bundle.lyn-ui.json> [dir] [--force]` | Install a shared bundle into `ui/components/` after checking that it compiles |
| `lynpy version` | Print `lyn-python` and Python versions |

An option that a command doesn't have is an error. A value follows `=` or a space: `--port=80`, `--port 80`.

## Presets

```bash
lynpy new my-app                    # two pages and a layout
lynpy new my-api --preset=api       # and JSON endpoints
lynpy new my-saas --preset=saas     # and a database, migrations, sign-up, sign-in and a page behind it
```

```bash
cd my-saas
lynpy migrate
lynpy make:crud Task --fields='title:string,due:date:nullable,done:bool'
lynpy serve
```

`--preset=saas` writes a random `LYN_APP_SECRET` to `.env`, which `.gitignore` leaves out of Git: give each server its own.

## Hot Module Replacement (`lynpy serve`)

`lynpy serve` enables state-preserving Hot Module Replacement (HMR) by default (pass `--no-hot` to turn it off):

- **State-preserving swaps:** editing `.lynpy` files (or `lyn.json`, `bootstrap.py`, and `.py` files in the project root, `ui/`, or `app/`) recompiles and updates open pages in place while keeping each island's `state()`, shared `context()`, and scroll position.
- **Bootstrap re-run:** saving the bootstrap file (or pointing lyn.json's `"bootstrap"` at another file) runs it again before the next request is handled. Middleware it added with `app.use()` on the previous run is removed first; channels, disks and other registrations by name are set again. If it raises, the error page shows it, and it runs again on each request until it is fixed.
- **CSS hot-swap:** editing any `.css` file in `public/` reloads only same-origin `<link rel="stylesheet">` tags without remounting islands.
- **Compile error overlay:** a JSX or Python syntax error renders an error overlay with file, line, and column over the current page without poisoning cached file timestamps; saving the fix clears the overlay and updates the page automatically.
- **SSE push + JSON poll fallback:** `DevServer` pushes fingerprint updates immediately over Server-Sent Events (`GET /_lyn/hmr` with `Accept: text/event-stream`), and automatically falls back to JSON polling (`{"code", "css", "version"}`, `Cache-Control: no-store`) under WSGI/ASGI servers.
- **Disabled in production:** when `LYN_ENV=production` / `APP_ENV=production` or `hot_reload=False`, `<meta name="lyn-hmr">` and `hmr.js` are never emitted, `/_lyn/hmr` returns `404`, and static pages ship 0 bytes of JavaScript. See [Lyn Studio, HMR, LSP & `AppTester`](studio-lsp-testing.md#hot-module-replacement-_lynhmr).

If the port is taken, `lynpy serve` says so and exits with status `1`, before the app starts. With `--reuse` it exits with status `0` when
the server there is the dev server of the same project, with hot reload on.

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
