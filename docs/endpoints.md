# JSON Endpoints, Validation & Middleware

Define REST JSON and multipart endpoints right inside `.lynpy` files using `@route`.

## Defining Endpoints

```python
@route("/api/health", method="GET")
def health():
    return {"ok": True, "service": "api"}

@route("/api/items/{item_id}", methods=["GET", "POST"])
def item_handler(item_id: int, request):
    return {"id": item_id, "method": request.method, "body": request.json}
```

Each parameter is bound **by name** (never by position), from:
- URL path params (`{item_id}` or `:item_id`)
- the query string, a JSON body's keys, and form fields
- `request` / `req` → `lyn.http.Request`
- `file` / `upload` / `<field_name>` → `lyn.http.UploadedFile`
- `files` → `dict[str, UploadedFile]`

A parameter that no request value names keeps its default; a required one that is missing is a `400` naming it
(`{"ok": false, "error": "Missing parameter(s): src", "data": null}`). Values are checked and converted against the
annotation, the same way as RPC arguments ([Typed arguments](#typed-arguments-rpc-and-endpoints)), and one that doesn't
fit is a `400`. A path parameter annotated `int`, `float` or `bool` that isn't one (`/api/items/abc` for
`item_id: int`) doesn't match the route: the URL is another route's, or a `404`.

```python
@route("/api/search")
def search(q: str = "", page: int = 1, tag: list = None, ids: list[int] = None):
    return {"q": q, "page": page, "tag": tag, "ids": ids}
```

`/api/search?page=2&tag=a&tag=b&ids=3&ids=1` gives `{"q": "", "page": 2, "tag": ["a", "b"], "ids": [3, 1]}`. A
`list` parameter gets every value of a repeated key, in order (`tag[]=` is not special); any other parameter gets the
last one (`request.query["tag"]` is `"b"`, `request.query_lists["tag"]` is `["a", "b"]`).

The `Request` also has `request.body` (the raw bytes), `request.json`, `request.query`, `request.query_lists`,
`request.cookies`, `request.headers` (lowercase names), `request.header(name)`, `request.method`, `request.path`,
`request.client_ip` and `request.user` (the signed-in user, or None).

Return any JSON-serializable `dict`/`list` (automatically sent as `200 application/json`), or return `lyn.http.Response` for custom status codes and headers.
Raise `RpcError("message", status)` to answer with that status and `{"ok": false, "error": "message", "data": null}`:
`RpcError` and `ValidationError` are available in every `.lynpy` file without an import (in other Python files,
`from lyn import RpcError`).

## Typed arguments (RPC and endpoints)

A server function called from the browser and an endpoint both check each argument against its annotation:

| Annotation | Accepts | Refuses (HTTP 400 `Invalid argument 'x': expected int`) |
| --- | --- | --- |
| `int` | `3`, `2.0`, `"12"` | `2.7`, `true`, `"0x10"`, a list or dict |
| `float` | `2`, `1.5`, `"1.5"` | `true`, `"nan"`, `"inf"`, NaN or Infinity |
| `str` | `"x"`, a number (`5` becomes `"5"`) | `true`, a list or dict |
| `bool` | `true`, `false`, `0`, `1`, `"true"`/`"false"`/`"yes"`/`"no"`/`"on"`/`"off"`/`"1"`/`"0"` | other strings and numbers |
| `list` / `list[int]` / `tuple` | a list (each item checked for `list[int]`, `list[str]`, ...) | a string, a dict |
| `dict` / `dict[str, int]` | an object | a list, a string |

`null` is refused unless the annotation allows it (`int | None`, `Optional[int]`) or the default is `None`
(`x: int = None`). Other annotations, and parameters without one, are not checked.

## Input Validation (`validate()`)

```python
clean = validate(
    {"title": title, "email": email, "priority": priority},
    {
        "title": "required|string|min:2|max:120",
        "email": "required|email",
        "priority": "required|in:low,medium,high",
    },
)
```

Supported rules: `required`, `string`, `int` / `integer`, `numeric`, `email`, `min:N`, `max:N`, `in:a,b,c`. On a field with
`int` / `integer` / `numeric`, `min` and `max` compare the number (`"100"` fails `integer|max:10`); otherwise they compare a
string's length, or count a list's items. An unknown rule name raises `ValueError`, so a typo can't pass silently. Failures raise `ValidationError`
which `App` renders as HTTP `422` with `{"ok": false, "error": "...", "data": {"errors": {...}}}`.

## JSON bodies

JSON bodies are parsed strictly: `NaN`, `Infinity` and numbers too big for a float make the body invalid, and
`float` parameters don't accept `"nan"` or `"inf"`. JSON nested deeper than 64 levels of lists and objects is refused
too (for an RPC call this counts its envelope, `{"fn": ..., "args": [...]}`, so an argument can nest 62 levels).
A body sent as `application/json` that is invalid gets a `400` on every path: endpoints, `/_lyn/rpc`, and code that
reads `request.json`:

```json
{"ok": false, "error": "Invalid JSON payload: nested deeper than 64 levels", "data": null}
```

(The RPC answer has no `data` key.) A lone UTF-16 surrogate escape in a string (`"\udc00"`) reads as U+FFFD.

JSON the server sends (endpoint results, RPC results, island state, live events) writes NaN and ±Infinity as
`null`, as JavaScript's `JSON.stringify` does, and floats in their shortest round-trip form (`0.1 + 0.2` is
`0.30000000000000004`). Integers beyond ±(2^53 − 1) are sent exactly, but the browser reads them as the nearest
double, so they can't round-trip through the browser (see docs/browser-stdlib.md).

## Middleware (`app.use()`)

```python
from lyn import App, Auth

app = App.from_config(".")
app.use(Auth.security_headers_middleware())
app.use(Auth.session_middleware(cookie_name="lyn_session"))
app.use(Auth.cors_middleware(origin="*"))
```

Write custom middleware as `def mw(req, next_fn): ... return next_fn(req)`.

### Named middleware for pages, endpoints and server functions

```python
# app/bootstrap.py
from lyn import Middleware, Response

@Middleware.define("members")
def members(req, next_fn):
    if not (req.user and req.user.get("member")):
        return Response.redirect("/join")
    return next_fn(req)
```

```python
@middleware("members")
def Club():
    return <h1>Members only</h1>

@middleware("members")
def book_table(day: str):
    return {"booked": day}

def Booking():
    def book():
        book_table("friday")
    return <button onClick={book}>Book</button>
```

```json
{ "middleware": ["members"] }
```

On a `Layout` it holds for every page inside, and in `lyn.json` for every request. A response that a middleware answers
with refuses a server function call with that status, or 403 for a redirect.

```python
# ui/pages/club/layout.lynpy
middleware("members")
def Layout(children=None):
    return <main>{children}</main>
```

`@auth`, `@permission` and `@rate_limit` are checked after the middleware. A name nobody defined is an error (500), never
skipped.

`App` is a WSGI application (`app(environ, start_response)`) and has an ASGI one (`app.asgi`), so any server can run
it; see docs/wsgi-asgi-frameworks.md. Under `lynpy serve` there is no entry file of yours: add middleware in
`app/bootstrap.py`, where `app` is the App that serves the project (see docs/auth-and-middleware.md):

```python
# app/bootstrap.py
from lyn import Auth

app.use(Auth.session_middleware(cookie_name="lyn_session"))
```

Without the session middleware too, the user signed in with the `lyn_session` cookie is `request.user` (the user
`@auth` checks); the middleware is for code that runs before Lyn's own routing.
