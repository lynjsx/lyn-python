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
than once, or one that calls the server, is computed only during server rendering: markup that changes in the browser
can't use it, and `lynpy check` says so (`total is computed when the server renders <Cart> ...`). Keep such a value
in `state()` instead.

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
       except RpcError as ex:  # the server refused it: ex.status and str(ex), see below
           err = str(ex)
   ```
3. **A server function directly**: `<button onClick={refresh}>` calls `refresh()` on the server (it takes no
   arguments then).

Handler code is ordinary Python, compiled to JavaScript with Python's meaning: assignments to state names update the
state, other names are locals of the handler (scoped as Python scopes them), and `try` with several `except`
clauses, unpacking, swaps (`xs[i], xs[j] = xs[j], xs[i]`), loops, keyword arguments and nested `def`s all work. Any
Python name can be used, `new`, `default` and `this` included. [Browser stdlib](browser-stdlib.md#statements-in-browser-code)
lists the statements and methods; anything else is a compile error with its line from `lynpy check`, `compile` and
`serve`, never JavaScript that fails in the page. An island whose code still throws is reported with its
component's name (a `lyn:error` event on `window`, `{ detail: { error, component, where } }`, and the console) and
keeps what it showed, and the page's other islands keep working: while its code registers (`where` is
`"registering"`), hydrates (`"hydrating"`, or `"rendering block 0"` for one block of markup it renders), or updates
(`"updating"`, `"updating text binding 0"`, `"updating block 0"`). Each block of an island is its own: one that
throws leaves the island's others working. After an SPA navigation or a hot reload, each component's code runs on its
own too, as on a first load: one whose code fails is reported (`"navigating"`, `"hot reload"`) and the components
after it still get theirs. Markup never makes a `<script>` or `<base>` element in the browser, whatever gives its
name; compiled markup names its tags in its source, so this only matters to hand-written browser code.

`<textarea value={text}>` works like `<input value={...}>`: the server renders the value as the textarea's content,
and the browser keeps it in step with the state.

A keyed row (`<li key={t["id"]}>`) that moves when its list changes keeps the focus and the caret of the input in it:
typing in a row that a re-sort moves goes on where it was.

### Sharing code between handlers

A function written inside the component runs in the browser, so handlers can share validation without a network
round trip:

```python
def save_title(title: str) -> str:      # module level, called by a handler: an RPC
    if not title.strip():
        raise RpcError("Title is required", 400)   # validate on the server too
    return title.strip()

def Board():
    title = state("")
    error = state("")

    def validate_title(t):              # inside the component: runs in the browser
        t = t.strip()
        if not t:
            return "Title is required"
        if len(t) > 80:
            return "Too long"
        return ""

    def add():
        error = validate_title(title)
        if not error:
            save_title(title)

    return <div><input value={title} onInput={lambda e: (title := e.target.value)} />
        <button onClick={add}>Add</button><p>{error}</p></div>
```

A module-level function is shared with the server instead: a handler that calls it calls the server (see below), and
markup that changes calls it in the browser only when no handler calls it. Keep the server's check as well: browser
code can be skipped by anyone.

## Direct Server RPCs (Zero `async`/`await`)

Calling any lowercase function in the same `.lynpy` file from an event handler registers it in `ServerRegistry` and compiles the browser call to `await __lyn.callServer("fn_name", [...])` automatically. A handler can call only this file's functions; one from another `.lynpy` file is a compile error (call it from a function of this file).

`RpcError` is available in every `.lynpy` file without an import: `raise RpcError("Not found", 404)` answers the call
with that status, and in the handler it is raised as an `RpcError` (`except RpcError as ex:`, `str(ex)`,
`ex.status`).

Each call's result is applied when its response arrives. Calls the user starts quickly one after another (`last =
bump_counter()` on every click) run at the same time and can finish in any order, so the last response to arrive
wins, not the last click. Where only the latest call should count, use `call()` below: it drops a response that a
newer call has replaced.

## Reactive `call()` Wrapper

Track external REST APIs, multipart `File`/`Blob` uploads with 0–100% `progress`, or async callbacks with race protection and automatic abort on unmount:

```python
data, status, error, loading, run, progress, error_data, code = call("/api/upload", method="POST")
```

Slots unpacked (use `_` to ignore any slot, and leave out the ones after the last you need):
- `data`: decoded JSON or text response (initialized from `initial=...`)
- `status`: `"idle" | "loading" | "success" | "error"`
- `error`: error string or `None`
- `loading`: `True` while in flight
- `run`: callable trigger (`run()` or `run(file)` or `run(url, body)`)
- `progress`: integer `0..100` upload progress (uses `XMLHttpRequest` automatically when bound)
- `error_data`: what a failed response said beyond its message, or `None`: the `"data"` of a JSON error answer
  (`{"errors": {"title": ["must be at least 3 characters"]}}` for `validate()`'s `422`, or what an `RpcError(...,
  data=...)` of a server function carries), or `{"errors": ...}` for an API that answers `{"errors": ...}`. `None`
  again when the next call starts and after one that succeeds.
- `code`: the HTTP status of the last response (`200`, `201`, `422`...): `0` before the first response, while a
  call is loading, and after a network error. A callback that returns something other than a `Response` (a server
  function's result, say) counts as `200`; a server function that raises `RpcError` gives its status. A response
  that a newer call replaced, or that arrives after the island left the page, never sets it.

Per-field errors from a form's `422`:

```python
@route("/api/tasks", method="POST")
def create_task(title: str = ""):
    return validate({"title": title}, {"title": "required|min:3"})

def NewTask():
    title = state("")
    _, _, error, loading, save, _, error_data, code = call("/api/tasks", method="POST", body={"title": title}, lazy=True)
    return <form onSubmit={lambda e: (e.preventDefault(), save())}>
        <input value={title} onInput={lambda e: (title := e.target.value)} />
        <small>{error_data["errors"]["title"][0] if error_data and "title" in error_data["errors"] else ""}</small>
        <button disabled={loading}>Save</button>
        {<p>Rejected ({code}): {error}</p> if code >= 400 else None}
    </form>
```

Binding `progress` makes the call an `XMLHttpRequest`; skip it with `_` to keep `fetch()`.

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
