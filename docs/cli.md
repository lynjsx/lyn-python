# CLI Commands & Scaffolding (`lynpy`)

The `lynpy` executable handles scaffolding, live development, static checking, route inspection, precompilation, background queues, cron schedules, and LSP 3.17.

## Command Reference

| Command | Purpose |
| --- | --- |
| `lynpy new <dir> [--preset=default\|minimal\|api\|saas] [--ext=lynpy\|lpy]` | Make an app in the standard layout ([Project structure](project-structure.md)), in a new or empty folder. `--saas` is short for `--preset=saas`. `--ext=lpy` names its source files `.lpy` ([File extensions](project-structure.md#file-extensions)) |
| `lynpy serve [dir] [--port 8080] [--host 127.0.0.1] [--no-hot]` (the port defaults to lyn.json's `port`) | Start the multi-threaded dev server with state-preserving HMR and Lyn Studio |
| `lynpy serve [dir] --split [--replicas=N] [--split-port=N]` | The same, with a process for each `@service` of the app ([Microservices](microservices.md)) |
| `lynpy serve [dir] --split=NAME` | Be the node of one service |
| `lynpy split:plan [dir] [--json]` | List the services and their functions |
| `lynpy check [dir] [--format=text\|json\|github]` | Compile & validate all source files, and lyn.json, without starting a server (ideal for CI) |
| `lynpy build [dir]` | Check every file, fill the cache, and write `wsgi.py` and `asgi.py` when there are none |
| `lynpy list [dir] [--json]` | Print discovered pages, endpoints, components, and server RPC functions |
| `lynpy compile <file>` | Print compiled Python SSR code, emitted JS, used runtime modules, and tree-shaken `py` helpers |
| `lynpy cache [dir]` | Precompile `.lynpy` files into `.lyn-cache/compiled/` |
| `lynpy clear [dir]` | Remove `.lyn-cache/`. When lyn.json's `cache` names another folder, only Lyn's own files in it go; one that holds something of the app (`.`, `ui`, `public`) is refused |
| `lynpy make:page <name> [dir]` | Write a page: `admin/report_list` is `ui/pages/admin/report_list.lynpy` |
| `lynpy make:component <Name> [dir]`, `make:model <Name> [dir]` | Write `ui/components/<Name>.lynpy`, or `app/models/<name>.py` |
| `lynpy make:migration <name> [dir] [--sql]` | Write `database/migrations/<time>_<name>.py` (or `.sql`). The time is in UTC, and later than that of the newest one there |
| `lynpy make:crud <Model> [dir] [--fields=...] [--ability=NAME \| --public] [--virtual] [--force]` | Write a page that edits a table, and the table when there is none. It asks for a sign-in unless `--public` is given, and the page for the accounts for the role admin (`--auth`: the default, said aloud; `--virtual`: one scrolling list of up to 10,000 rows instead of pages) ([Database](database.md#a-page-for-a-table)) |
| `lynpy migrate [dir]`, `migrate:rollback [dir] [--steps=N]`, `migrate:status [dir]` | Apply the migrations, undo the last batches, list them |
| `lynpy queue:work [dir] [--once]` | Run the durable background job queue worker |
| `lynpy queue:status [dir]`, `queue:failed [dir]` `[--json]` | Count the jobs, or list the failed ones |
| `lynpy queue:retry <job_id> [dir]`, `queue:retry --all [dir]` | Queue failed jobs again |
| `lynpy schedule:run [dir]` | Execute all cron tasks due for the current minute |
| `lynpy schedule:work [dir]`, `schedule:list [dir]` | Keep running and execute them every minute, or list them |
| `lynpy lsp` | Start the stdio Language Server Protocol (LSP 3.17) server |
| `lynpy ui:list [--json]` | List the built-in UI components: `DataTable`, `Pagination`, `VirtualList`, `CrudPanel` |
| `lynpy ui:add <Component> [dir] [--force]`, `ui:add --all [dir]` | Copy a built-in component, or all of them, into `ui/components/` ([Built-in UI Components](ui-components.md)) |
| `lynpy ui:export <file.lynpy> [--out=...] [--name=...] [--version=...] [--author=...] [--description=...] [--tags=a,b]` | Package a component as a shareable `.lyn-ui.json` bundle (default `dist/ui/<Name>.lyn-ui.json`) |
| `lynpy ui:install <bundle.lyn-ui.json> [dir] [--force]` | Install a shared bundle into `ui/components/` after checking that it compiles, and that the app has the other components it needs |
| `lynpy version` | Print `lyn-python` and Python versions |
| `lynpy help [command]` | List the commands, or say more of one (`lynpy migrate --help` too) |

An unknown command, or an option that a command doesn't have, is an error, and nothing is written. A value follows `=` or a space:
`--port=80`, `--port 80`.

`[dir]` is the app's folder; without it, the current one or the nearest above it with a `lyn.json`. In a folder without an app the
commands say so and stop.

Commands run the app's bootstrap file (its database, jobs and tasks), but not the migrations it may start with
`Db.Migrator().run_dir()`: those run when the app is served, or with `lynpy migrate`.

## Presets

```bash
lynpy new my-app              # pages, a database, sign-up, sign-in and a dashboard
lynpy new my-site --minimal   # two pages, a layout and a Counter component
lynpy new my-api --api        # JSON endpoints and a table, no pages
lynpy new my-saas --saas      # the default, and projects that belong to who made them, and settings
```

```bash
cd my-saas
lynpy migrate
lynpy make:crud Task --fields='title:string,due:date:nullable,done:bool'
lynpy serve
```

`make:crud` ends with the page's address, who may open it, and how to get in.

Every preset writes a random `APP_KEY` to `.env`, which `.gitignore` leaves out of Git: give each server its own
(`LYN_APP_SECRET`, when set, is used instead). The name in `lyn.json` and `.env` comes from the folder: `my-saas` is
"My Saas".

## Hot Module Replacement (`lynpy serve`)

`lynpy serve` enables state-preserving Hot Module Replacement (HMR) by default (pass `--no-hot` to turn it off):

- **State-preserving swaps:** editing `.lynpy` and `.lpy` files (or `lyn.json`, `app/bootstrap.py`, and `.py` files in the project root, `ui/`, or `app/`) recompiles and updates open pages in place while keeping each island's `state()`, shared `context()`, and scroll position.
- **Python modules:** when a `.py` file of the app that is in use is saved, all of the app's modules are loaded again at the next request, with the bootstrap file and the `.lynpy` files that import them. What a module kept in memory (a list, a cache) starts anew; installed packages stay as they are.
- **lyn.json:** saved settings count from the next request on, but for `port` and `database`: restart the server for these.
- **Bootstrap re-run:** saving the bootstrap file (or pointing lyn.json's `"bootstrap"` at another file) runs it again before the next request is handled. What it added on the previous run is removed first: middleware from `app.use()`, scheduled tasks and event listeners, so nothing runs twice; channels, disks and other registrations by name are set again. If it raises, the error page shows it, and it runs again on each request until it is fixed.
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
