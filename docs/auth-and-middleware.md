# Auth, Sessions, CSRF & OAuth 2.0 (`lyn.Auth`)

Zero-dependency security primitives built on Python's `hashlib`, `hmac`, and `secrets`.

## Password Hashing (PBKDF2-HMAC-SHA256)

```python
from lyn import Auth

hashed = Auth.hash_password("s3cret-pass")
assert Auth.verify_password("s3cret-pass", hashed) is True
assert Auth.verify_password("wrong", hashed) is False
```

## Signed Stateless Sessions

```python
Auth.set_secret(Env.require("LYN_APP_SECRET"))

token = Auth.encode_session({"id": 42, "email": "ada@example.com", "role": "admin"}, ttl=86_400)
payload = Auth.decode_session(token)  # returns dict or None if tampered/expired
```

Attach the session middleware to hydrate `req.user` automatically from a cookie:

```python
app.use(Auth.session_middleware(cookie_name="lyn_session"))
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
- Exceeding `@rate_limit` returns HTTP `429` with `retry_after`.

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
