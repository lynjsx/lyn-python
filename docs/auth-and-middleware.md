# Auth, Sessions, CSRF & OAuth 2.0 (`lyn.Auth`)

Zero-dependency security primitives built on Python's `hashlib`, `hmac`, and `secrets`.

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

- in production (`LYN_ENV` or `APP_ENV` = `production`), signing or checking a session raises `LynError`;
- anywhere else, Lyn makes a random secret for the process and logs a warning, so sessions and signed URLs end
  when the process stops.

There is no built-in default secret. Sessions and `LocalDisk` signed URLs use separate keys derived from the
secret (`Auth.derived_key("session")`, `Auth.derived_key("storage")`), so neither signature works for the other.
Tokens without an expiry are refused.

Attach the session middleware to hydrate `req.user` automatically from a cookie, and set the cookie with
`Auth.session_cookie()`, which is `HttpOnly`, `SameSite=Lax` and `Secure` by default:

```python
app.use(Auth.session_middleware(cookie_name="lyn_session"))

# after a successful login, in an endpoint:
return Response.json({"ok": True}, headers={"set-cookie": Auth.session_cookie(token, ttl=86_400)})
```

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

Both decorators work the same on server functions (RPC) and on `@route` endpoints. A user has an ability when
`user.can(ability)` is true, or, for a dict user, when it is in `user["abilities"]` or equals `user["role"]`
(`role == "admin"` has every ability). Rate limits count per function and client IP.

### Cross-site requests

- RPC calls need the `X-Lyn-Rpc: 1` header (or a token checked by `Config.csrf_verifier`). Other sites can't
  send it without a CORS preflight.
- `@route` endpoints refuse POST, PUT, PATCH and DELETE requests that a browser marks as cross-site
  (`Sec-Fetch-Site: cross-site`, or an `Origin` that isn't the request's host) when the body is one an HTML form
  can send: form-encoded, multipart, `text/plain` or none. JSON bodies need a preflight, so your CORS policy
  decides those. Same-origin pages, and non-browser clients that send neither header, are not affected.
- Pages set a `_lyn_csrf` cookie (`HttpOnly`, and `Secure` over HTTPS) and put its token in
  `<meta name="csrf-token">`, where the browser runtime reads it.

## CSRF & OAuth 2.0 PKCE (S256)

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
