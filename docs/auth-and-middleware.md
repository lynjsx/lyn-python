# Auth, Sessions, CSRF & OAuth 2.0 (`lyn.Auth`)

Zero-dependency security primitives built on Python's `hashlib`, `hmac`, and `secrets`.

## Sign in, sign out

```python
from lyn import Auth, RpcError

@rate_limit(max=5, per=60)
def sign_in(email: str, password: str):
    user = Auth.attempt(email=email, password=password)
    if not user:
        raise RpcError("Wrong email or password.", 422)
    return user["name"]

def SignIn():
    email = state("")
    password = state("")
    error = state("")

    def submit(e):
        e.preventDefault()
        try:
            sign_in(email, password)
            navigate("/dashboard")
        except Exception as ex:
            error = ex.message

    return (
        <form onSubmit={submit}>
            <input type="email" value={email} onInput={lambda e: (email := e.target.value)} />
            <input type="password" value={password} onInput={lambda e: (password := e.target.value)} />
            <p role="alert">{error}</p>
            <button>Sign in</button>
        </form>
    )
```

`Auth.attempt()` looks the account up in the `users` table, checks the password hash and sets the session cookie on the
answer, from a server function as well as from an `@route`. It returns the user without the password column, or `None`.

```python
def sign_out():
    Auth.logout()          # the token stops working at once, and the cookie is cleared
```

```python
# app/bootstrap.py: the defaults, and what to change when your table differs
Auth.configure(
    table="users",
    id_column="id",
    password_column="password",      # `password_hash` is found by itself
    login_redirect="/login",
    session_cookie="lyn_session",
)
```

```python
Auth.attempt(email=email, active=1, password=password)        # other columns narrow the account
Auth.attempt(email=email, password=password, remember=3600)   # an hour instead of 14 days
Auth.login(user, remember=86_400)                             # you checked who it is yourself
```

The session holds the id, so a changed role or a deleted account counts from the next request on. A wrong email takes as
long as a wrong password, and a hash made with fewer iterations than today's default is replaced at sign-in.

## Sign in with GitHub, Google, Discord, Microsoft or OpenID Connect

```python
# app/bootstrap.py
from lyn import Env, OAuth

OAuth.provider("github", client_id=Env.require("GITHUB_ID"), client_secret=Env.require("GITHUB_SECRET"),
               redirect_uri="https://app.example.com/auth/github/callback")

# Any OpenID Connect provider: its endpoints are read from the issuer
OAuth.provider("okta", issuer="https://id.example.com", client_id="...", client_secret="...",
               redirect_uri="https://app.example.com/auth/okta/callback")
```

```python
from lyn import Auth, Db, OAuth, Response

@route("/auth/{name}")
def start(name: str):
    return OAuth.redirect(name)

@route("/auth/{name}/callback")
def finish(name: str, request):
    account = OAuth.callback(name, request)
    key = {"provider": account.provider, "provider_id": account.id}
    user = Db.table("users").where(key).first()
    if user is None:
        Db.table("users").insert({**key, "email": account.email, "name": account.name})
        user = Db.table("users").where(key).first()
    Auth.login(user, remember=14 * 86_400)
    return Response.redirect("/dashboard")
```

The state, the PKCE verifier and the code exchange are handled: a callback this browser didn't start is a 400. `email` is
an address the provider verified; one it didn't is `unverified_email`, so find accounts by `provider` and `id`.

```python
# In a test: no network
OAuth.http = lambda method, url, headers, body: (200, '{"access_token": "t", "id": 7, "login": "ada"}')
```

## API tokens

```python
token = Auth.issue_token(user, ttl=3600)      # the client sends `Authorization: Bearer <token>`
Auth.revoke_token(token)
```

```python
link = Auth.issue_token({"id": user["id"]}, type="password-reset", ttl=900)
data = Auth.verify_token(link, type="password-reset")                   # None for any other type
Auth.issue_token(user, audience="mobile")
Auth.verify_token(token, audience="mobile", leeway=30)                  # 30 s for clocks that differ
```

A Bearer token of type `access` signs its user in for pages, endpoints and server functions, as the cookie does. Anyone who
holds a token can read its payload, but not change it.

## Password Hashing (PBKDF2-HMAC-SHA256)

```python
from lyn import Auth

hashed = Auth.hash_password("s3cret-pass")   # 600 000 iterations (Auth.PASSWORD_ITERATIONS)
assert Auth.verify_password("s3cret-pass", hashed) is True
assert Auth.verify_password("wrong", hashed) is False

# At login, upgrade hashes made with fewer iterations:
if Auth.verify_password(password, user["password"]) and Auth.needs_rehash(user["password"]):
    User.update_by_id(user["id"], {"password": Auth.hash_password(password)})
```

## Signed Stateless Sessions

```python
Auth.set_secret(Env.require("LYN_APP_SECRET"))

token = Auth.encode_session({"id": 42, "email": "ada@example.com", "role": "admin"}, ttl=86_400)
payload = Auth.decode_session(token)  # returns dict or None if tampered/expired
```

The secret comes from `Auth.set_secret(...)` or the `LYN_APP_SECRET` environment variable. Without one:

- in production (`LYN_ENV` or `APP_ENV` = `production`, or a name that isn't known, such as `staging`), signing or checking a session raises `LynError`;
- anywhere else, Lyn makes a random secret for the process and logs a warning, so sessions and signed URLs end
  when the process stops.

In production the secret must be at least 32 bytes, or signing raises `LynError`. There is no built-in default
secret. Sessions and `LocalDisk` signed URLs use separate keys derived from the
secret (`Auth.derived_key("session")`, `Auth.derived_key("storage")`), so neither signature works for the other.
Tokens without an expiry are refused.

Pages, endpoints and server functions see the signed-in user as `request.user` and `Auth.user()` (the user `@auth`
checks); a middleware sees them with `Auth.user()`. A token you make yourself goes in a cookie with
`Auth.session_cookie()`, which is `HttpOnly`, `SameSite=Lax` and `Secure` by default:

```python
# after a login of your own, in an endpoint:
return Response.json({"ok": True}, headers={"set-cookie": Auth.session_cookie(token, ttl=86_400)})

# at logout: the token stops working at once, not only when it expires
Auth.revoke_session(req.cookies.get("lyn_session"))

# when the password changes or the account is disabled: every token made for this user so far (payload "id")
Auth.revoke_user_sessions(user["id"])
```

Every token has its own id (`_sid`), so each login makes a new one. `Auth.revoke_session()` keeps the id in
`Cache` until the token would have expired: with several processes, use a shared store (`Cache.use(...)` with
Redis or a shared folder). `Cache.flush()` leaves these entries in place. While `App` handles a request, `Auth.login()` (without `remember=`) changes only
that request's user, never other requests'. The Flask, Django and FastAPI integrations do the same for the views of the host
app. Where none of them handles the request, put it in `with Auth.request_scope():`; outside one, `Auth.login()` sets
the user of the whole process (for scripts and tests).

## Protecting RPCs & Endpoints (`@auth`, `@rate_limit`)

```python
@auth("admin")
@rate_limit(max=30, per=60)
def delete_account(account_id: int):
    return {"deleted": account_id}
```

- Unauthenticated requests receive HTTP `401`.
- Authenticated users lacking the required ability/role receive HTTP `403`.
- Exceeding `@rate_limit` returns HTTP `429` with `retry_after` and a `Retry-After` header.

Both decorators work the same on server functions (RPC), on `@route` endpoints and on page components (a guest
who opens an `@auth` page is redirected to `Auth.login_redirect()`; a user without the ability gets `403`). A user
has an ability when `user.can(ability)` is true, or, for a dict user, when it is in `user["abilities"]` or equals
`user["role"]` (`role == "admin"` has every ability). Rate limits count per function and client IP
(`Request.client_ip`: behind a reverse proxy, list it in `trusted_proxies` or `LYN_TRUSTED_PROXIES`, or every
visitor shares the proxy's address). An IPv6 client counts by its /64 network. With several processes, set a
shared `Cache` store (Redis or a folder), or each process counts on its own.

### What a guard covers

`@auth`, `@permission` and `@rate_limit` check calls from outside: a page, an endpoint, an RPC call (each one in a
batch), a call from the admin console.

- On a **`Layout`** they hold for every page inside it, except the sign-in page (`Auth.login_redirect()`).
- On a **component** inside a page, `@auth` and `@permission` leave it out for visitors they refuse. `@rate_limit` works
  on pages and layouts only.
- **Your own code isn't checked.** A page that calls `list_orders()` while it renders gets the orders, also when
  `list_orders` has `@auth` for its RPC calls. Put `@auth` on the page too.
- A function or component with a guard, or any other decorator, is never compiled into browser JavaScript (only
  `functools.cache` and `lru_cache` are ignored there).

Write arguments out: `@auth("admin")`, `@rate_limit(max=30, per=60)`. A guard that can't work is a compile error: a constant
instead of a string, an unknown option, a second `@auth`, a guard on a function that nothing outside can call or inside
another function, a bare `auth("admin")` with no `def` below it. To reuse a guard, name it: `boss_only = auth("boss")`, then
`@boss_only`. `Permissions.grant([...])` while a request is handled holds for that request; at startup it holds for everybody.

Middleware sees `req.path` as routes are matched with it: decoded, and without a trailing slash (`/admin/` is
`/admin`). Still, a guard on the page or its layout is safer than comparing paths.

### Cross-site requests

- RPC calls need the `X-Lyn-Rpc: 1` header (or a token checked by `Config.csrf_verifier`). Other sites can't
  send it without a CORS preflight, and a call a browser marks as another site's is a 403 even when your CORS
  middleware lets it through. Let one in by name: `"rpc_origins": ["https://partner.example"]` in `lyn.json`.
- Only functions that browser code calls answer at `/_lyn/rpc`. One whose name starts with `_` is private: calling it from
  a handler is a compile error.
- `@route` endpoints refuse POST, PUT, PATCH and DELETE requests that a browser marks as cross-site
  (`Sec-Fetch-Site: cross-site`, or an `Origin` that isn't the request's host) when the body is one an HTML form
  can send: form-encoded, multipart, `text/plain` or none. JSON bodies need a preflight, so your CORS policy
  decides those. Same-origin pages, and non-browser clients that send neither header, are not affected.
- Pages set a `_lyn_csrf` cookie (`HttpOnly`, and `Secure` over HTTPS) and put its token in
  `<meta name="csrf-token">`, where the browser runtime reads it.

## Granular RBAC: Permission Objects, Roles & User Groups

Beyond `@auth("admin")` role checks, `lyn.Permissions` provides granular **Permission Objects**, **Roles**, and **User Groups** that can be managed visually in the **Access Control** tab at `/_lyn/admin#rbac` or configured programmatically in Python.

### Declaring & Checking Permissions in `.lynpy`

Permission keys used in `.lynpy` files are auto-discovered for the `/_lyn/admin#rbac/permissions` catalog and role permission matrix:

- **JSX tags**: `<div permission="tasks.delete">...</div>` and `<BillingPanel permission="billing.view" />`
- **Component, page, endpoint, or RPC decorator** (repeatable): `@permission("analytics.view", label="View Sprint Analytics", group="Analytics", fallback="<p>Restricted</p>")`
- **Programmatic checks**: `isAllowed("key")` and `is_allowed("key")` in top component bodies, inline JSX, and server functions

### `Auth.can(...)` & Gate Delegation

Register custom gates with `Auth.define_gate(ability, callback)`. When `Auth.can(ability, *args, user=...)` is evaluated — including for `@auth(...)` and `@admin(ability=...)` checks:

1. If an explicit gate is registered for `ability` via `Auth.define_gate(...)`, that callback runs first.
2. Otherwise (when no extra positional `args` are passed), `Auth.can(...)` delegates directly to `Permissions.allowed(ability, user)`, resolving the user's Roles, User Groups, wildcards (`"*"`, `"tasks.*"`, `"billing:*"`), and OR expressions (`"tasks.edit|tasks.manage"`).

### Programmatic Roles & User Groups (`lyn.Permissions`)

```python
from lyn import Auth, Permissions

# Register an explicit gate (checked before RBAC fallback)
Auth.define_gate("billing.refund", lambda user: user.get("role") == "admin")

# Auto-creates 7 RBAC tables when Db is connected (in-memory fallback otherwise)
Permissions.ensure_tables()
Permissions.define("reports.export", label="Export Reports", category="Reports")

role = Permissions.create_role(
    name="Sprint Lead",
    permissions=["tasks.*", "analytics.view", "reports.export"],
)

group = Permissions.create_user_group(
    name="Sprint Leads",
    role_ids=[role["id"]],
    member_ids=[2],
)

Permissions.allowed("tasks.delete", user)               # matches "tasks.*"
Permissions.allowed("tasks.edit|tasks.manage", user)    # OR expression
Permissions.allowed_all(["tasks.view", "analytics.view"], user)
snapshot = Permissions.inspect_user(2)
```

See [Admin Console (/_lyn/admin) & Granular RBAC](admin.md) for the full RBAC guide, built-in login, and production `/_lyn/admin` security options.

## CSRF tokens, and OAuth by hand

```python
csrf = Auth.generate_csrf_token()
assert Auth.verify_csrf(csrf, csrf)

pkce = Auth.pkce_pair()  # {"verifier": ..., "challenge": ..., "method": "S256"}
url = Auth.oauth_authorize_url(
    endpoint="https://accounts.google.com/o/oauth2/v2/auth",
    client_id="client-123",
    redirect_uri="https://app.example.com/auth/callback",
    state="random-state",
    code_challenge=pkce["challenge"],
)
```

## Middleware and app setup under `lynpy serve`

`lynpy serve` runs no entry file of yours, so the app setup goes in the bootstrap file (lyn.json's `"bootstrap"`,
usually `app/bootstrap.py`). It runs once when the project loads, before any request, with two names already set:

- `app`: the `App` that serves the project. `app.use(...)`, `app.admin(...)` and the other `App` methods work there;
  the bootstrap file runs before the App object exists, so what it does to `app` is applied as soon as it does.
- `project`: the `Project` (its config, routes and server functions).

```python
# app/bootstrap.py
from lyn import Auth, Env, Live

Auth.set_secret(Env.require("LYN_APP_SECRET"))
Live.channel("feed")

def timing(req, next_fn):
    res = next_fn(req)
    res.headers["server-timing"] = "app"
    return res

app.use(timing)
app.use(Auth.session_middleware())
```

The same file serves `lynpy serve` and production (`App.from_config(".")` in a WSGI or ASGI entry file runs it too).
Under `lynpy serve`, saving the bootstrap file (or changing lyn.json's `"bootstrap"`) runs it again on the next
request; the middleware the previous run added is removed first, so it isn't added twice. Registrations by name
(`Live.channel`, `Storage.register`, `Admin.register`) are simply made again.
