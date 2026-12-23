# Pages, Layouts, Dynamic Routes & SPA Navigation

`lyn-python` maps `.lynpy` files under `ui/pages/` directly to HTTP GET routes.

## File-Based Routing

| File | Component | URL Pattern |
| --- | --- | --- |
| `ui/pages/index.lynpy` | `def Index():` | `/` |
| `ui/pages/about.lynpy` | `def About():` | `/about` |
| `ui/pages/blog/post.lynpy` | `def Post(slug: str):` | `/blog/post/:slug` |
| `ui/pages/users/profile.lynpy` | `def Profile(user_id: int):` | `/users/profile/:user_id` |

Required parameters of a page component become URL path segments automatically, converted when annotated `: int`,
`: float` or `: bool`. A segment that isn't one (`/users/profile/abc` for `user_id: int`) doesn't match the page, so
it is another route's URL or a 404.

File and folder names become kebab-case URL segments: `ui/pages/exp/echo_rpc.lynpy` (`def EchoRpc():`) and
`ui/pages/exp/EchoRpc.lynpy` are both served at `/exp/echo-rpc`, and `/exp/echo_rpc` is a 404.

## The request: query string, cookies, the signed-in user

A page reads the request through a parameter named `request` (give it the default `None`, or it would be a path
segment).

```python
def Search(request=None):
    q = request.query.get("q", "")
    page = int(request.query.get("page", "1") or 1)
    theme = request.cookies.get("theme", "light")
    user = Auth.user()  # the signed-in user, or None (also request.user)
    return <p>{q} page {page} ({theme})</p>
```

`request.query` has the last value of each key; `request.query_lists` has them all (`?tag=a&tag=b`). A server
function (RPC) can take `request` the same way: `def who(x: int, request=None)` gets the request of the call, and
the browser passes only `x`.

### Typed query parameters

```python
# /orders?state=paid&page=2&tag=a&tag=b
def Orders(state: Query[str] = "open", page: Query[int] = 1, tag: Query[list[str]] = []):
    return <p>{state}, page {page}, {", ".join(tag)}</p>
```

A value that isn't of the type (`?page=x`) leaves the default. Other parameters with a default are never set from the
URL, so a visitor can't switch on `def Report(show_all: bool = False)`.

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

## Errors in a page

An exception while a page renders answers `500` with an HTML page (`<title>Lyn error</title>`). Who sees the details depends on
where the browser is:

- In debug mode (the dev server), a browser on the same computer gets the exception's type and message, the source file and line, and
  the stack. Passwords and keys in them are replaced by dots.
- Everybody else gets a plain page, from the dev server too: a phone on your network, a tunnel's visitor. The rule is the one
  [Lyn Studio](studio-lsp-testing.md#lyn-studio-_lynstudio) goes by; a guard that lets somebody into Studio changes nothing here.
- In production the page only says "Internal Server Error".

The terminal (the `lyn` logger) always has the traceback, with the lines of your `.lynpy` files. The same goes for the page of a file
that doesn't compile, and for the JSON that a server function or an endpoint answers with. An `RpcError("message", status)` raised by a page answers with its status
and message. A client that asks for JSON only (`Accept: application/json`) gets the JSON error
`{"ok": false, "error": "..."}` instead. `Page.redirect()` to another host without `allow_external=True` raises, so
it is such a 500 too.

Rendering that nests too deep (a recursive component) fails that request only, with a 500, and the server goes on
serving. Components can nest at least 150 levels: Python's recursion limit (1000 frames) is the bound.

## SPA Navigation & Shallow History

With `"navigation": "spa"` in `lyn.json`, internal `<a>` clicks swap page content in place while preserving layout islands and shared `context()`. Add `data-reload` on links that should trigger a full load.

The server marks what can be swapped: the body is inside `<lyn-slot data-pe-slot="">`, each layout's `children`
inside `<lyn-slot data-pe-slot="layout:Layout">` (the layout's file under `ui/pages`, then its component), and
`<meta name="lyn-layouts">` lists the page's layouts. A click swaps what is inside the deepest layout both pages share
(or the whole body), so that layout's islands keep their state. `<meta name="lyn-version">` fingerprints the browser
runtime: when the next page's differs (after a deploy), it loads in full. The slots have `display: contents`, so they
don't affect your CSS layout.

From event handlers, call `navigate(...)`:

```python
navigate("/dashboard")                              # SPA page swap
navigate("/?filter=high", shallow=True)             # History pushState without reload
navigate("/login", replace=True)                    # Replace current history entry
```
