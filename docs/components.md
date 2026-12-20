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
other such locals, literals, browser-safe builtins and pure helper functions from the same file. A local may be assigned
again with `=` (`text = text.strip()`), and code reads the value it has at that line.

A value only the server can compute (it reads the database or a file, or is built in a loop) isn't available to markup
that changes in the browser, and `lynpy check` says so. Keep such a value in `state()` instead.

When the body chooses the value with `if`, you can declare the variable with `state()` to show readers that it changes
on the page:

```python
def Counter():
    count = state(0)
    level = state("low")
    if count > 2:
        level = "high"

    return <p>{level} <button onClick={lambda: (count := count + 1)}>{count}</button></p>
```

`level` starts at `"low"` and follows `count`. Because the body assigns it, it is a derived local and works exactly like
`level = "low"`. If nothing it reads is state, it is computed once, on the server.

## Conditions: `if`

An `if` that reads state works the way it reads. Values assigned in its branches update in the browser, and so does the
markup the component returns from them:

```python
def Inbox(user: str):
    messages = state(load_messages(user))
    opened = state(None)

    label = "No messages"
    if len(messages) > 9:
        label = "Lots of messages"
    elif messages:
        label = f"{len(messages)} messages"

    if opened is not None:
        return <article><button onClick={lambda: (opened := None)}>Back</button><p>{messages[opened]["body"]}</p></article>
    return <section>
        <h2>{label}</h2>
        <ul>{[<li key={m["id"]} onClick={lambda: (opened := i)}>{m["subject"]}</li> for i, m in enumerate(messages)]}</ul>
    </section>
```

The browser turns the branches into conditional expressions: `label` is recomputed from them, and when `opened` changes,
it renders the markup of the return that now applies. These work too:

- `elif`, nested `if`s, `a if c else b`, and markup assigned in a branch (`panel = <div>...</div>`)
- `match` on plain values (`case "a" | "b":`, `case _ if n > 3:`)
- annotated assignments (`label: str = "x"`), and returning nothing (`return`, `return None`, or no return at the end)
- a handler that reads such a local sees its current value, also when the branches choose the handler itself
  (`go = lambda: ...`)

`Page.title()`, `Page.head()` and `Page.redirect()` follow the same paths: after `if opened is not None: return ...`, a
title applies only while that return doesn't.

When state chooses between returns, the component's element is a `<div style="display: contents">` around the markup of
the return that applies. HTML allows no `<div>` directly inside `<tbody>` or `<tr>`, so keep the `<tr>` outside such a
component, or return one `<tr>` and put the condition inside it.

### Branches for some visitors only

The server decides a condition that reads no state. The browser gets the answer, and the page carries nothing that only
the other branch reads:

```python
def Salaries(is_admin: bool):
    shown = state(False)
    if not is_admin:
        return <p onClick={lambda: (shown := not shown)}>{"Ask your manager for access." if shown else "Not for you"}</p>
    rows = state(load_salaries())
    if shown:
        return <ul>{[<li key={r["name"]}>{r["name"]}: {r["salary"]}</li> for r in rows]}</ul>
    return <button onClick={lambda: (shown := True)}>Show salaries</button>
```

A visitor who isn't an admin gets no `rows`. The same goes for values assigned in branches (`if is_admin: label =
secret`), for `Page.title()` after such a return, and for the part of a condition that reads no state (`if shown and
is_admin`, in any order, also behind `not` or in a local: `show = shown and is_admin`, then `if show:` or
`if show is not False:`). Written in the `if` itself, such a condition can use anything Python can, as it never runs in
the browser.

A condition on state that is asked twice has one answer, so a guard may come first: after `if shown and not is_admin:
return ...`, what is behind the next `if shown:` isn't sent to a visitor who isn't an admin. `n == 0` and `n != 0`, or
`n > 0` and `n <= 0`, count as each other's opposite. The compiler doesn't link other conditions (`n > 5` with `n > 0`,
or `n > 0` with a function that tests it): what either can lead to is sent. The safest guard reads no state: `if not
is_admin: return ...`.

What it doesn't cover:

- The code of every branch, with the text written in it, is in the page's JavaScript. A secret doesn't belong in it as a
  literal: pass it as data.
- It is about what the page holds. A server function that a handler calls can be called by anyone who can load the page:
  check permissions in it (see [Auth & Middleware](auth-and-middleware.md)).
- In a conditional expression inside markup (`{secret if is_admin else "-"}`) the browser decides. The server still
  leaves out what the visitor's page can't come to read. In an event handler it doesn't: there, put the `if` around the handler.
- A prop is sent whole: a guest's markup that the browser renders and that reads `user["name"]` puts all of `user` in the
  page. Pass `name={user["name"]}` instead.
- The value of a `context()` is shared between components, so it is always sent.

The server decides once, when it renders the page. A condition behind an `if` on state is decided then too, even when the
page doesn't show that branch yet.

### What can't be followed

A few things keep a value from being recomputed. Each is a compile error at its line when browser code reads the value:

```text
ui/pages/cart.lynpy:5:9: total depends on state, but it is changed with +=, which the browser can't follow. Assign it
with =: total = total + ...
```

- Changing it in a loop, with `+=`, in place (`rows.append(x)`, `d["k"] = x`), with `:=`, or in a `try`, a `with` or a
  `match` that takes its value apart (`case [a, *rest]:`). Use one expression (`sum(...)`, `[... for ... in ...]`) or
  assign it with `=` in the branches of an `if`.
- A `return` inside a loop, a `with`, a `try` or such a `match`, when what is returned depends on state. Where only props
  or the server's own data decide it, it works. (An exception that the returned markup itself raises doesn't make the
  browser switch to the `except` branch.)
- `state()`, `context()`, `live()` and `call()` inside an `if`, or below a return that depends on state. Put them at the
  top of the component.
- Assigning a `context()`, `live()` or `call()` variable in the body (`n = 5`). Its value comes from other components or
  from the server; change it in an event handler.
- Changing one `state()` variable in the body and in an event handler: `state variable "n" is computed in the component
  body and also changed in an event handler`. The next change of state would overwrite what the handler set. Let handlers
  change one variable, and compute a second one from it.
- `{children}` in markup that an `if` on state chooses (a return, or markup in a local): keep it in markup that stays, and
  put the condition around what changes.
- A component [the browser can't render](#components-in-lists-and-conditions), in any markup that changes.

## Components in Lists and Conditions

A component without state or event handlers also works in markup the browser renders again: in a list over state, in a
condition on state, or with a prop that reads state. It can be in the same file or in another one.

```python
# ui/components/status_badge.lynpy
def StatusBadge(label: str, done: bool = False):
    return <b class={"badge green" if done else "badge gray"}>{label}</b>
```

```python
# ui/pages/tasks.lynpy
def Tasks():
    tasks = state([{"id": 1, "title": "Write docs", "done": False}])

    def finish():
        tasks = [{**t, "done": True} for t in tasks]

    return <main>
        <button onClick={finish}>Finish all</button>
        <ul>{[<li key={t["id"]}>{t["title"]} <StatusBadge label="Task" done={t["done"]} /></li> for t in tasks]}</ul>
    </main>
```

The page gets such a component's code, with the helpers it calls, only when markup like this uses it. So don't keep
secrets in it. One with `@permission` is sent only to visitors who have the permission.

These can't be there, and `lynpy check` says so at the tag:

| Component | What to do |
|---|---|
| With `state()`, `context()`, `live()`, `call()` or event handlers | Write its markup in the list or condition, or keep the tag where it always is, with props that don't change |
| With `@auth` or another decorator, or a `@permission` that has a `fallback` | Put the condition inside the component |
| That uses a server function, an import or the database | Compute the value on the server and pass it as a prop |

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
state (not of one [the body computes](#reactive-state-state--derived-locals)), other names are locals of the handler
(scoped as Python scopes them), and `try` with several `except` clauses, unpacking, swaps (`xs[i], xs[j] = xs[j],
xs[i]`), loops, keyword arguments and nested `def`s all work. Any Python name can be used, `new`, `default` and `this`
included. [Browser stdlib](browser-stdlib.md#statements-in-browser-code) lists the statements and methods; anything else
is a compile error with its line from `lynpy check`, `compile` and `serve`, never JavaScript that fails in the page. An
island whose code still throws is reported with its component's name (a `lyn:error` event on `window`, `{ detail: {
error, component, where } }`, and the console) and keeps what it showed, and the page's other islands keep working:
while its code registers (`where` is `"registering"`), hydrates (`"hydrating"`, or `"rendering block 0"` for one block
of markup it renders), or updates (`"updating"`, `"updating text binding 0"`, `"updating block 0"`). Each block of an
island is its own: one that throws leaves the island's others working. After an SPA navigation or a hot reload, each
component's code runs on its own too, as on a first load: one whose code fails is reported (`"navigating"`, `"hot
reload"`) and the components after it still get theirs. Markup never makes a `<script>` or `<base>` element in the
browser, whatever gives its name; compiled markup names its tags in its source, so this only matters to hand-written
browser code.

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

The browser knows a server function by its name alone, so two files can't each have a `save()` that a handler calls: a compile
error names both places. Pages and layouts are known by their folder, so each folder may have its own `Index`.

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
@permission("tasks.delete")
def delete_task(task_id: int):
    Db.table("tasks").where("id", task_id).delete()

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

            {<a href="/tasks/new">New Task</a> if isAllowed("tasks.create") else None}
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
