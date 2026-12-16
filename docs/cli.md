# CLI Commands & Scaffolding (`lynpy`)

The `lynpy` executable handles scaffolding, live development, static checking, route inspection, precompilation, background queues, cron schedules, and LSP 3.17.

## Command Reference

| Command | Purpose |
| --- | --- |
| `lynpy new <dir>` | Scaffold a new `.lynpy` project with layout, interactive home page, static page, and CSS |
| `lynpy serve [dir] [--port 8080] [--host 127.0.0.1] [--no-hot] [--split=ROLE]` | Start the multi-threaded dev server with hot reload and Lyn Studio |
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

## CI Check Example (GitHub Actions)

```bash
lynpy check --format=github
```

On any JSX or Python syntax error, `lynpy check` exits with status `1` and emits GitHub Actions annotations (`::error file=...,line=...,col=...::...`).

## Inspecting Zero-JS vs Interactive Output

```bash
lynpy compile ui/pages/about.lynpy
# === JS (modules: ; py: ) ===
# (0 bytes — static component)
```
