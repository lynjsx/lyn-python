# Common Snippets & Cookbook

Copy-ready recipes for everyday patterns in `.lynpy`.

## Interactive Counter

```python
def Counter(initial: int = 0):
    count = state(initial)
    return (
        <div>
            <button onClick={lambda: (count := count - 1)}>−</button>
            <span>{count}</span>
            <button onClick={lambda: (count := count + 1)}>+</button>
        </div>
    )
```

## Form Submit Calling a Python Server Function (Zero `async`/`await`)

```python
def subscribe(email: str):
    clean = validate({"email": email}, {"email": "required|email"})
    return f"Subscribed {clean['email']}!"

def Newsletter():
    email = state("")
    msg = state("")
    err = state("")

    def submit(e):
        e.preventDefault()
        err = ""
        try:
            msg = subscribe(email)
            email = ""
        except Exception as ex:
            err = ex.message

    return (
        <form onSubmit={submit}>
            <input type="email" value={email} onInput={lambda e: (email := e.target.value)} />
            <button type="submit">Join</button>
            {<p class="ok">{msg}</p> if msg else None}
            {<p class="err">{err}</p> if err else None}
        </form>
    )
```

## Filtered List Comprehension with Keyed Diffing

```python
def TodoList(initial_items: list):
    items = state(initial_items)
    query = state("")
    visible = [it for it in items if query.lower() in it["title"].lower()]

    return (
        <section>
            <input value={query} onInput={lambda e: (query := e.target.value)} placeholder="Filter..." />
            <ul>{[
                <li key={it["id"]}>{it["title"]}</li>
                for it in visible
            ]}</ul>
        </section>
    )
```

## File Upload with Live 0–100% Progress (`call()`)

```python
def Uploader():
    data, status, err, loading, upload, progress = call("/api/upload", method="POST")

    def on_pick(e):
        if e.target.files[0]:
            upload(e.target.files[0])

    return (
        <div>
            <input type="file" disabled={loading} onChange={on_pick} />
            {<progress max="100" value={progress}>{progress}%</progress> if loading else None}
            {<p>Saved: {data["filename"]}</p> if status == "success" else None}
            {<p class="err">{err}</p> if err is not None else None}
        </div>
    )
```

## Protected Server RPC with `@auth` and `@rate_limit`

```python
@auth("admin")
@rate_limit(max=20, per=60)
def purge_cache() -> dict:
    Cache.flush()
    return {"purged": True}
```
