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

Automatic parameter injection matches:
- URL path params (`{item_id}` or `:item_id`, auto-cast when annotated `: int`)
- Query string, JSON body, and form fields by parameter name
- `request` / `req` → `lyn.http.Request`
- `file` / `upload` / `<field_name>` → `lyn.http.UploadedFile`
- `files` → `dict[str, UploadedFile]`

Return any JSON-serializable `dict`/`list` (automatically sent as `200 application/json`), or return `lyn.http.Response` for custom status codes and headers.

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

JSON bodies are parsed strictly: `NaN`, `Infinity` and numbers too big for a float make the body invalid, and
`float` parameters don't accept `"nan"` or `"inf"`.

## Middleware (`app.use()`)

```python
from lyn import App, Auth

app = App.from_config(".")
app.use(Auth.security_headers_middleware())
app.use(Auth.session_middleware(cookie_name="lyn_session"))
app.use(Auth.cors_middleware(origin="*"))
```

Write custom middleware as `def mw(req, next_fn): ... return next_fn(req)`.
