# Pages, Layouts, Dynamic Routes & SPA Navigation

`lyn-python` maps `.lynpy` files under `ui/pages/` directly to HTTP GET routes.

## File-Based Routing

| File | Component | URL Pattern |
| --- | --- | --- |
| `ui/pages/index.lynpy` | `def Index():` | `/` |
| `ui/pages/about.lynpy` | `def About():` | `/about` |
| `ui/pages/blog/post.lynpy` | `def Post(slug: str):` | `/blog/post/:slug` |
| `ui/pages/users/profile.lynpy` | `def Profile(user_id: int):` | `/users/profile/:user_id` |

Required parameters of a page component become URL path segments automatically, with automatic `int` conversion when annotated `: int`.

## Explicit `@route` Overrides

```python
@route("/products/{slug}")
def ProductShow(slug: str):
    Page.title(f"Product {slug}")
    return <article><h1>{slug}</h1></article>
```

## Nested Layouts (`layout.lynpy`)

Place a `layout.lynpy` defining `def Layout(children=None):` in `ui/pages/` or any subdirectory. Layouts compose automatically from outermost to innermost:

```python
def Layout(children=None):
    Page.head('<link rel="stylesheet" href="/style.css">')
    return (
        <div>
            <header><a href="/">Home</a> <a href="/about">About</a></header>
            <main>{children}</main>
        </div>
    )
```

## Custom 404 Page (`not_found.lynpy`)

Define `def NotFound():` in `ui/pages/not_found.lynpy` to render a custom HTTP 404 page wrapped in your layout.

## SPA Navigation & Shallow History

With `"navigation": "spa"` in `lyn.json`, internal `<a>` clicks swap page content in place while preserving layout islands and shared `context()`. Add `data-reload` on links that should trigger a full load.

From event handlers, call `navigate(...)`:

```python
navigate("/dashboard")                              # SPA page swap
navigate("/?filter=high", shallow=True)             # History pushState without reload
navigate("/login", replace=True)                    # Replace current history entry
```
