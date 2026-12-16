# Components, State, `call()` & Drag-and-Drop

Ready-made components (`DataTable`, `Pagination`, `VirtualList`, `CrudPanel`) are one command away: see
[Built-in UI Components](ui-components.md).

In `.lynpy`, **Capitalized functions** (`def Counter(...)`) are UI components and **lowercase functions** (`def save_task(...)`) are server helpers or Server RPCs.

## Static vs Interactive Components

- If a component declares **no** `state()`, `context()`, `live()`, `call()`, reactive `Page.*`, or `on*` event handlers, it is **static** and ships **0 bytes of JavaScript**.
- If it uses any of those, `lyn-python` hydrates it as a lightweight island (`data-pe-id` + JSON state script) and bundles only the JS runtime modules it uses.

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

## Attributes that are escaped, sanitized or refused

- Every attribute value is HTML-escaped. URL attributes (`href`, `src`, `action`, `formaction`, `poster`,
  `cite`, `xlink:href`, `<object data>`, `codebase`) become `about:blank` when their scheme could run script
  (`javascript:`, `data:text/html`, ...), both in server rendering and when the browser updates them.
- `html={...}` and `srcdoc={...}` are HTML: never pass user data. `srcdoc` accepts only `raw_html(...)`, and the
  browser runtime never sets it from data.
- Event handlers are camelCase (`onClick={handler}`). A lowercase `onclick={expr}` is a compile error, because
  it would put the value in the page as script. A lowercase string literal you write yourself
  (`onclick="track()"`) stays as it is.
