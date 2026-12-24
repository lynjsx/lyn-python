# WSGI, ASGI, FastAPI, Flask & Django Integration

`lyn-python` runs standalone with `lynpy serve` or embeds cleanly into any Python web server or framework with **zero extra dependencies**.

```bash
lynpy build                                                  # checks the app, writes wsgi.py and asgi.py
LYN_ENV=production gunicorn wsgi:application -w 4 -b 0.0.0.0:8000
```

A built app is in production also without `LYN_ENV`, unless its `.env` says `APP_ENV=local`, as in a new app: set it to `production`
on the server, with an `APP_KEY` of its own.

With more than one process, share what they keep: `Queue.use_database()`, `Live.use_database()` (or `use_redis()`) and a
`Cache` store in `app/bootstrap.py`.

## 1. Standalone WSGI (Gunicorn / uWSGI / Waitress)

```python
# wsgi.py
from lyn import wsgi_app

application = wsgi_app(".")
# gunicorn wsgi:application -w 4 -b 0.0.0.0:8000
```

`wsgi_app(".")` returns an `App`, and an `App` *is* a WSGI application: `App.from_config(".")` can be handed to any
WSGI server directly, after adding middleware to it:

```python
# wsgi.py
from lyn import App, Auth

application = App.from_config(".")
application.use(Auth.security_headers_middleware())
# or, with the standard library only:
#   from wsgiref.simple_server import make_server
#   make_server("127.0.0.1", 8000, application).serve_forever()
```

Middleware and other setup that `lynpy serve` should use too belongs in `app/bootstrap.py`, where `app` is the App
being served (see [Auth & Middleware](auth-and-middleware.md#middleware-and-app-setup-under-lynpy-serve)): every
way of starting the app runs that file.

## 2. Standalone ASGI (Uvicorn / Hypercorn)

```python
# asgi.py
from lyn import AsgiApp

app = AsgiApp(".")
# uvicorn asgi:app --host 0.0.0.0 --port 8000
```

Lyn's request handling is synchronous (no `async`/`await` in app code), so the ASGI app runs each request in a
worker thread (`asyncio.to_thread`), and pulls `live()` SSE streams in threads too. A slow handler or an open
SSE stream never blocks the event loop, and a stream stops when its client disconnects. Request bodies larger
than `max_body_bytes` (16 MiB by default) get HTTP 413, under WSGI, ASGI and the dev server alike.

Pages are sent with `Cache-Control: private, no-cache` (each holds its visitor's CSRF token), and so are endpoint
answers to requests with a cookie or an `Authorization` header; RPC answers and errors are `no-store`. A response that
sets its own `Cache-Control` keeps it.

The built-in server behind `lynpy serve` is for development. It takes a body only with a `Content-Length` (chunked
uploads get HTTP 501), refuses malformed headers, drops clients that take too long, and serves at most 256 connections.

## 3. FastAPI & Starlette

Mount Lyn's runtime endpoints (`/_lyn/assets`, `/_lyn/rpc`, `/_lyn/live`, `/_lyn/studio`) and embed `.lynpy` islands directly into FastAPI HTML responses:

```python
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from lyn import mount_fastapi

api = FastAPI()
lyn_ui = mount_fastapi(api, ".", mount_path="/_lyn")

@api.get("/", response_class=HTMLResponse)
async def home():
    island = lyn_ui.render("Counter", initial=5)
    return f"<!doctype html><html><body>{island}</body></html>"
```

`Auth.login()` in an endpoint or dependency holds for that request only. Call `mount_fastapi` after `add_middleware` for
your own middleware, so that it runs inside that scope too.

## 4. Flask (Jinja2 `{{ lyn(...) }}` Helper)

```python
from flask import Flask, render_template_string
from lyn import init_flask

flask_app = Flask(__name__)
init_flask(flask_app, ".")

@flask_app.route("/")
def index():
    return render_template_string('<h1>Flask + Lyn</h1>{{ lyn("Counter", initial=3) }}')
```

`init_flask` wraps `flask_app.wsgi_app` with `WsgiMiddleware` for `/_lyn/*` and registers the `lyn()` Jinja2 global returning safe `RawHtml` (`__html__`).

## 5. Django Views, Middleware & Templates

```python
from django.http import HttpResponse
from lyn import DjangoAdapter

lyn_django = DjangoAdapter(".")

# Middleware in settings.py or custom wrapper:
# mw = lyn_django.middleware(get_response, response_factory=HttpResponse)

def dashboard(request):
    island = lyn_django.render_component("Counter", initial=10)
    return HttpResponse(f"<!doctype html><html><body>{island}</body></html>")
```

`Auth.login()` in a view holds for that request only when this middleware is installed. Without it, wrap the view's work in
`with Auth.request_scope():`.

Because `RawHtml` implements `__html__()`, Django and Jinja2 templates render it safely without double-escaping.

## Studio and the Admin Console under another server

With hot reload on (`hot=True`), [Lyn Studio](studio-lsp-testing.md#lyn-studio-_lynstudio), `/_lyn/hmr` and an Admin
Console without a password answer only a visitor at this computer. Another server decides what Lyn sees of the visitor:

- A server may change or fold what a tunnel sent. Uvicorn with `--forwarded-allow-ips='*'` and Daphne with
  `--proxy-headers` take the client's address from `X-Forwarded-For`, which a visitor can write too. Under WSGI,
  `X_Forwarded_For` and `X-Forwarded-For` have one name, so on some servers (Gunicorn with
  `--header-map dangerous`) one replaces or joins the other. So Lyn believes no address there: a request with any address
  header is refused, even when it says `127.0.0.1`. You don't have to set anything for these, nor for Hypercorn,
  Werkzeug, Flask and Django.
- **Waitress needs a setting.** Since 3.0 it removes `X-Forwarded-For` and `Forwarded` by default, so Lyn can't tell a
  tunnel's visitors from you. In development, start it with `waitress-serve --no-clear-untrusted-proxy-headers ...`
  (`clear_untrusted_proxy_headers=False` in `serve()`), or use `lynpy serve`.
- Over a Unix socket there is no address, so Studio doesn't answer.
- An adapter of your own passes the address that connected and says that a server is in front:
  `Request.build(..., remote_ip=peer or "", through_server=True)`.

In production (`LYN_ENV=production`) all of these tools are off, except an Admin Console with an access rule.
