# Components, State, `call()` & Drag-and-Drop

Ready-made components (`DataTable`, `Pagination`, `VirtualList`, `CrudPanel`) are one command away: see
[Built-in UI Components](ui-components.md).

In `.lynpy`, **Capitalized functions** (`def Counter(...)`) are UI components and **lowercase functions** (`def save_task(...)`) are server helpers or Server RPCs.

## Static vs Interactive Components

- If a component declares **no** `state()`, `context()`, `live()`, `call()`, reactive `Page.*`, or `on*` event handlers, it is **static** and ships **0 bytes of JavaScript**.
- If it uses any of those, `lyn-python` hydrates it as a lightweight island (`data-pe-id` + JSON state script) and bundles only the JS runtime modules it uses.
- An island's page state holds the props its browser code reads, and no others. A prop that a handler or a reactive part does read is in the page's source in full: pass `name={user["name"]}` rather than the whole `user` row.

## Reactive State (`state()`) & Derived Locals

```python
def ProductCard(sku: str, name: str, price: float):
    qty = state(1)
    total = qty * price  # derived automatically in both SSR and browser!

    return (
        <article>
            <h2>{name}</h2>
            <p>{qty} × {f"{price:.2f}"} = <strong>{f"{total:.2f}"}</strong></p>
            <button onClick={lambda: (qty := max(1, qty - 1))}>−</button>
            <button onClick={lambda: (qty := qty + 1)}>+</button>
        </article>
    )
```

Locals computed only from props or constants (`step = max(1, row_height)`) are computed in the browser as well, when a
reactive part of the component uses them. This works when their expression is something the browser can compute: props,
other such locals, literals, browser-safe builtins and pure helper functions from the same file. A local assigned more
than once, or one that calls the server, is computed only during server rendering.

## Event Handlers (Two Pythonic Styles)

1. **Inline `lambda` with walrus `:=`** (100% valid Python 3.8+):
   ```python
   <input value={draft} onInput={lambda e: (draft := e.target.value)} />
   <button onClick={lambda: (count := count + 1)}>+</button>
   ```
2. **Local `def` handlers** (multi-statement, `try/except`, `if/else`, zero `nonlocal` boilerplate needed — the compiler injects `nonlocal` automatically!):
   ```python
   def add_task(e):
       e.preventDefault()
       err = ""
       try:
           tasks = create_task(draft)
           draft = ""
       except Exception as ex:
           err = ex.message
   ```

## Direct Server RPCs (Zero `async`/`await`)

Calling any lowercase function in the same `.lynpy` file from an event handler registers it in `ServerRegistry` and compiles the browser call to `await __lyn.callServer("fn_name", [...])` automatically.

## Reactive `call()` Wrapper

Track external REST APIs, multipart `File`/`Blob` uploads with 0–100% `progress`, or async callbacks with race protection and automatic abort on unmount:

```python
data, status, error, loading, run, progress = call("/api/upload", method="POST")
```

Slots unpacked (use `_` to ignore any slot):
- `data`: decoded JSON or text response (initialized from `initial=...`)
- `status`: `"idle" | "loading" | "success" | "error"`
- `error`: error string or `None`
- `loading`: `True` while in flight
- `run`: callable trigger (`run()` or `run(file)` or `run(url, body)`)
- `progress`: integer `0..100` upload progress (uses `XMLHttpRequest` automatically when bound)

## HTML5 Drag-and-Drop

All HTML5 DnD events (`onDragStart`, `onDragOver`, `onDragEnter`, `onDragLeave`, `onDrop`, `onDragEnd`) compile natively with full access to `e.preventDefault()` and `e.dataTransfer`:

```python
<article
    draggable="true"
    onDragStart={lambda e: handle_drag_start(e, task["id"])}
    onDragEnd={handle_drag_end}
>
    {task["title"]}
</article>
```

## Trusted HTML (`html={...}`) and `onMount`

- `<div html={rendered_markdown} />` injects trusted HTML (cannot also have children; isolated with `data-pe-html=""` so island hydration never touches its inner DOM).
- `<canvas onMount={init_chart} />` runs once when mounted; returning a cleanup function runs it when unmounted.

## Granular Permission Rendering (`permission="..."`, `@permission`, `isAllowed`)

Guard JSX elements, child components, or whole `.lynpy` components with **Permission Objects** managed by the built-in RBAC engine (`permission`, `is_allowed`, and `isAllowed` are automatically available in every `.lynpy` file). Unauthorized elements are omitted during both Python SSR and reactive browser updates, and the `permission` attribute is stripped so it never leaks into DOM HTML. (Markup that the browser re-renders is in the page's JavaScript, where anyone can read it: keep secrets in data that the server sends, not in the markup. A component with `@permission` or `@auth` stays on the server, so use one in a block the browser doesn't re-render.)

```python
# 1. Component-level permission decorator (with optional fallback markup)
@permission("billing.view", label="View Billing", group="Billing", fallback="<p>Upgrade required</p>")
def BillingPanel():
    return <section>Invoices</section>

# 2. JSX element tag, component tag, top body & inline JSX checks
def TaskCard(task: dict):
    can_manage = isAllowed("board.manage")
    if not is_allowed("tasks.view"):
        return ""

    return (
        <article class="card">
            <h3>{task["title"]}</h3>

            <div permission="tasks.delete" class="danger-zone">
                <button onClick={lambda: delete_task(task["id"])}>Delete</button>
            </div>

            <BillingPanel permission="billing.view" />

            {<button onClick={open_create}>New Task</button> if isAllowed("tasks.create") else None}
            {<a href="/export">Export CSV</a> if is_allowed("tasks.export") else <span>Read-only</span>}
            {<span class="badge">Manager</span> if can_manage else None}
        </article>
    )
```

- Both `isAllowed("key")` and `is_allowed("key")` work in top component bodies and inline JSX expressions, and support OR expressions (`"tasks.edit|tasks.manage"`) as well as role wildcards (`"*"`, `"tasks.*"`, `"billing:*"`).
- Effective permissions for the active user are evaluated during SSR and hydrated into `<meta name="lyn-permissions" content="[...]">` (and kept in sync across SPA navigations) so reactive browser islands match server-side checks.

See [Admin Console (/_lyn/admin) & Granular RBAC](admin.md) for Roles, User Groups, and the `/_lyn/admin#rbac` Access Control console.

## Attributes that are escaped, sanitized or refused

- Every attribute value is HTML-escaped. URL attributes (`href`, `src`, `action`, `formaction`, `poster`,
  `cite`, `xlink:href`, `<object data>`, `codebase`) become `about:blank` when their scheme could run script
  (`javascript:`, `data:text/html`, ...), both in server rendering and when the browser updates them.
- `html={...}` and `srcdoc={...}` are HTML: never pass user data. `srcdoc` accepts only `raw_html(...)`, and the
  browser runtime never sets it from data.
- Event handlers are camelCase (`onClick={handler}`). A lowercase `onclick={expr}` is a compile error, because
  it would put the value in the page as script. A lowercase string literal you write yourself
  (`onclick="track()"`) stays as it is.
