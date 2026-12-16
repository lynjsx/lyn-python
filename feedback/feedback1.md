# Feedback #1: security hardening audit

An audit of the lyn-python framework itself (not of an app built with it) at commit `ece8c7f` (v0.2.0) on
2026-12-16. It follows the same method and severity scale as Lyn PHP's
[feedback #3](../../phpeir/feedback/feedback3.md). Several Lyn PHP findings were looked for here too, because
lyn-python was ported from it. Some were already fixed in the shared browser runtime (`lyn.js`, `nav.js`) and are
not listed. Others came back in the Python-only code.

**How findings were checked.** Each finding below was reproduced with a probe script or a real HTTP request
against the unchanged code. The probes are in [probes/](probes/): `probe.py`, `asgi_probe.py`, `proto.cjs` (Node) and `attrs.py`. Run them from any directory. They print `VULNERABLE` or `ok` for each check, and were written against the unfixed code. Findings
marked *(code-read)* were traced through the code but not run. Nothing that could not be confirmed is included.

Severity:
- **Critical**: a stranger can run code or take over accounts with no help from the developer.
- **High**: an exploit, outage or data loss that needs only a common app pattern or setup.
- **Medium**: needs a specific app pattern, or is a documented feature that doesn't work.
- **Low**: hardening, robustness, or a doc error.

| # | Finding | Severity | Area | Status |
|---|---|---|---|---|
| 1 | Lyn Studio answers any network client and any website | High | Dev tools | **Fixed**, tested |
| 2 | Sessions and storage URLs are signed with a public default secret | High | Auth, Storage | **Fixed**, tested |
| 3 | `@auth("ability")` and `@rate_limit` do nothing on `@route` endpoints | High | Endpoints | **Fixed**, tested |
| 4 | Service nodes never check the mesh signature | High | Mesh | **Fixed**, tested |
| 5 | Prototype pollution in the browser Python stdlib (`py.js`) | High | Browser runtime | **Fixed**, tested |
| 6 | SMTP STARTTLS and SMTPS don't verify the server certificate | High | Mail | **Fixed**, tested |
| 7 | One SSE request freezes an ASGI server's event loop | High | Live, ASGI | **Fixed**, tested |
| 8 | `timeout=nan` keeps an SSE stream open forever | Medium | Live | **Fixed**, tested |
| 9 | Endpoints accept cross-site form and multipart posts (CSRF) | Medium | Endpoints | **Fixed**, tested |
| 10 | RPC keyword arguments skip type coercion and accept undeclared names | Low | RPC | **Fixed**, tested |
| 11 | Internal exception messages are sent to the client | Medium | HTTP | **Fixed**, tested |
| 12 | No request body size limit | Medium | HTTP | **Fixed**, tested |
| 13 | CR/LF in a redirect URL or header value splits the response | Medium | HTTP | **Fixed**, tested |
| 14 | `Model.create` / `update_by_id` accept any column (mass assignment) | Medium | ORM | **Fixed**, tested |
| 15 | Transactions on DB-API connections commit every statement | Medium | Database | **Fixed**, tested |
| 16 | `UploadedFile.validate()` trusts the client's MIME type | Medium | Uploads | **Fixed**, tested |
| 17 | Other hardening and robustness gaps | Low | Various | **Fixed**, tested |

None of these is caught by the existing suite: 24 tests, all passing. One test (`test_studio_endpoints_and_env_redaction`)
posts to Studio without the header the fix for #1 will require, so it will need that header.

> **Status after the fixes (2026-12-16, uncommitted).** All 17 findings are fixed, and each has a test in
> `tests/test_feedback1_security.py` (27 tests). The suite went from 24 tests to 51, all passing. The probe
> scripts were rerun against the fixed code and no longer reproduce the findings. The new tests use APIs the old
> code didn't have, so they were not run against it: the probes are the before-and-after evidence.
>
> Two existing tests changed because behaviour changed on purpose. The Studio test sends `X-Lyn-Studio: 1`
> (#1). The mesh test sets the receiving node's secret (#4).
>
> **Upgrade notes** (changes an app may notice):
> - Sessions and `LocalDisk` signed URLs are signed with derived keys (#2), so tokens and URLs issued before the
>   upgrade stop validating. Production without `LYN_APP_SECRET` now raises instead of signing.
> - A `Db.Model` must declare `fillable` (or `guarded`) before `create()` / `update_by_id()` (#14), as in Lyn PHP.
> - Service nodes need `LYN_SERVICE_SECRET`, and `Service.call` refuses to send unsigned calls (#4).
> - `SmtpDriver` refuses AUTH without TLS to a non-loopback host (#6).
> - RPC calls with more arguments than the function takes get a 400 (#10).
> - A lowercase `on*={expr}` is a compile error, and `srcdoc` accepts only `raw_html(...)` (#17).
> - Unexpected exceptions return `Internal Server Error` unless `debug` is on, which hot reload turns on (#11).

---

## 1. Lyn Studio answers any network client and any website — High

`/_lyn/studio` is on whenever hot reload is (`Config.studio_enabled()`), so `lynpy serve` turns it on by default.
`App._route_request` hands every request under the Studio path to `Studio.handle`, which checks nothing: not the
client address, not the `Host` header, not the origin.

- **From the network.** With `lynpy serve --host 0.0.0.0`, which is usual in Docker, anyone on the network can read
  `/_lyn/studio/api/*`. Probe: a request from `203.0.113.9` with `Host: evil.example` gets **200**.
- **From any website (CSRF).** `POST /_lyn/studio/api/live/notify` parses the body as JSON whatever the
  `Content-Type`. A page on any site can therefore send it as a `text/plain` "simple request", with no CORS preflight,
  and push forged events into any Live channel, private ones included. Probe: **200**.
- **DNS rebinding.** With no `Host` check, a rebinding page can read every Studio API. That includes
  `/api/live`, which returns the last 50 events of *every* channel and skips the channel guards, and `/api/queue`,
  which returns job payloads.
- The env redaction regex misses common names such as `SMTP_PASS`, `DB_PWD` or `SESSION_SALT`.

> **Fixed.** `Studio.allows()` checks a loopback client, no proxy headers, and a loopback or `studio_hosts`
> Host. API calls need `X-Lyn-Studio: 1`, POSTs need JSON, and the page sends `X-Frame-Options: DENY`. The
> redaction regex was widened. The plan below was followed, plus the proxy-header check.

**Fix.** Studio answers only when the client address is loopback and the `Host` header, if there is one, names a
loopback host. `Config.studio_hosts` lets you add trusted hosts. Every API call must carry `X-Lyn-Studio: 1`. That
forces a CORS preflight, so other sites can't send it. POST bodies must also be `application/json`. Widen the
redaction regex. Requests that are refused get a 404, as if Studio were off.

## 2. Sessions and storage URLs are signed with a public default secret — High

`Auth.secret()` falls back to the literal `"lyn-dev-secret-change-in-production"`. `LocalDisk` falls back to
`"lyn-dev-storage-secret"`. If an app forgets `LYN_APP_SECRET`, anyone can mint a session cookie for any user and
role, or a signed URL for any private file. Probe: a token for `{"role": "admin"}` signed with the default string
passes `Auth.decode_session`, and a forged `signed_url` for `private/report.pdf` passes `verify_signed_url`.

Sessions and storage URLs also share one key with no purpose separation. A signature made for one use is checked
by the same HMAC key as the other.

> **Fixed** as planned. `Env.is_production()`, `Auth.derived_key()`; sessions without `_exp` are also refused.

**Fix.** Remove both literals. With no secret configured, production (`LYN_ENV` / `APP_ENV` = `production`) raises a
clear error. Anywhere else, a random per-process secret is generated, with a one-time warning. Sessions and
storage URLs use separate keys derived from the app secret (`HMAC(secret, "lyn:session")` and
`HMAC(secret, "lyn:storage")`).

## 3. `@auth("ability")` and `@rate_limit` do nothing on `@route` endpoints — High

`App._handle_endpoint` checks only that *some* user is logged in. It never checks the ability, and it never applies
`@rate_limit`. Probe: `@auth("admin") @route("/api/admin/wipe")` returns **200** for `{"role": "viewer"}`, and
`@rate_limit(max=1)` lets 3 of 3 requests through. RPC calls do get both checks, so the same decorator means
different things depending on how the function is reached.

> **Fixed.** `check_auth()` and `RateLimiter` are shared by RPC and endpoints; a 429 carries `Retry-After`.

**Fix.** Move the ability and rate-limit checks out of `ServerRegistry.invoke_one` into shared helpers, and call
them from endpoints too.

## 4. Service nodes never check the mesh signature — High

`Service.call` signs the body (`X-Lyn-Service-Sig`), but nothing on the receiving side ever calls
`Service.verify_signature`. A node started with `--split=billing` therefore runs its `@service("billing")`
functions for anyone who can reach it. Probe: a call with `X-Lyn-Service-Sig: garbage` returns **200** and runs the
function.

Further problems:
- The calling user is not forwarded, so a function with both `@auth` and `@service` always returns 401 on the node.
- Signatures carry no timestamp or nonce, so a captured call can be replayed forever.
- With no secret configured, `Service.call` sends unsigned calls without complaint.
- `docs/microservices.md` shows `Env.get("LYN_SERVICE_SECRET", "shared-hmac-secret")`, a public fallback secret.

> **Fixed** as planned (`Service.verify_request`, `Service.set_secret`, `Service.identity`). The split-node
> refusal comes before `@auth`, so a direct call gets 403 whoever makes it.

**Fix.** Signed calls carry `ts`, a `nonce` and the caller's identity inside the signed body. The receiving RPC
handler verifies the signature (HMAC over the exact body), refuses any call more than 60 s old or with a nonce it
has seen before, and runs the function as the forwarded user. On a split node, the role's `@service` functions
refuse unsigned calls (403), and the node refuses all of them (503) if `LYN_SERVICE_SECRET` is unset. `Service.call`
refuses to send without a secret. The doc example loses its fallback.

## 5. Prototype pollution in the browser Python stdlib (`py.js`) — High

Compiled browser code turns `d[k]` into `__pe.py.getitem(d, k)` and `d[k] = v` into `__pe.py.setitem(d, k, v)`. Both
read and write inherited properties. So `prefs[section][key] = True`, with `section` set to `"__proto__"` by data,
writes to `Object.prototype` (probe `proto.cjs`: afterwards `({}).isAdmin === true`). Any later read of a missing key
on any object in the page, the runtime's included, then sees the attacker's value. Lyn PHP's runtime was hardened
against this (`lyn.js` `hasOwn`/`setOwn`), but the Python-only `py.js` was not. No specific DOM-XSS gadget was
chained in this audit.

> **Fixed.** Non-dict objects (DOM nodes, class instances) still read inherited properties, but never
> `__proto__`, `constructor` or `prototype`. `runtime/dist` was rebuilt, and only `lyn.js`, `py.json` and the
> manifest changed.

**Fix.** `getitem` on a dict reads own keys only. `setitem` defines `__proto__` as an own data property, as
`JSON.parse` does. `mod`'s `%(key)s` formatting also reads own keys only. Then rebuild `runtime/dist`.

## 6. SMTP STARTTLS and SMTPS don't verify the server certificate — High

`SmtpDriver.deliver` calls `smtp.starttls()` with no SSL context and builds `smtplib.SMTP_SSL` without one. The
standard library then uses `ssl._create_stdlib_context()`, which is `CERT_NONE`: no certificate or hostname check.
An attacker in the network path can present any certificate and read the `AUTH` password and every message.
Probe: `starttls()` is called with `context=None`.

> **Fixed**, plus a refusal to send credentials without TLS to a non-loopback host (`allow_plaintext_auth=True`
> overrides it).

**Fix.** Pass `ssl.create_default_context()` to both, or a context given by the developer.

## 7. One SSE request freezes an ASGI server's event loop — High

`App.asgi` runs the whole request synchronously on the event loop. For `/_lyn/live?stream=1`, that includes
`Response.to_asgi` iterating the SSE generator, which blocks in `queue.get(timeout=0.25)` until the stream's
deadline (25 s by default, 30 s at most). While it runs, Uvicorn or Hypercorn serves nothing else. Any anonymous
visitor can do this with one request: no channel needs to be authorized. Probe `asgi_probe.py`: a 50 ms
`asyncio.sleep` in another task took **1.51 s** while one SSE client was connected with `timeout=1.5`.

> **Fixed.** To notice a disconnect without waiting for the next event, an idle SSE stream yields an empty
> chunk on each 0.25 s tick (PEP 3333 allows this; ASGI and the dev server skip empty chunks). It also sends a
> `: ping` comment every 15 s, so WSGI servers find a closed connection.

**Fix.** `App.asgi` runs dispatch in a worker thread (`asyncio.to_thread`, which copies contextvars). It pulls stream
chunks in a thread too, and stops when the client disconnects.

## 8. `timeout=nan` keeps an SSE stream open forever — Medium

`float("nan")` gets through `min(max(t, 0.05), 30.0)` unchanged, so the deadline is NaN and `rem <= 0` is never true.
The stream then never ends, and only a failed write (when an event arrives) would stop it. Each such request
holds a dev-server or WSGI worker thread forever. Under ASGI, with #7 unfixed, it freezes the server permanently.
Probe: still open after 3 s, against a 30 s maximum. A non-numeric `since` (`?since=abc`) also returns a 500.

> **Fixed** as planned. At most 100 channels are read per request.

**Fix.** Parse `timeout` and `since` strictly: a finite number, clamped, with the default on bad input. Return 400
for a bad cursor.

## 9. Endpoints accept cross-site form and multipart posts (CSRF) — Medium

RPC requires a custom header, which forces a CORS preflight, but `@route` endpoints check nothing.
An HTML form on any site can POST `application/x-www-form-urlencoded` or `multipart/form-data` to
`@route(..., method="POST")`, and the browser sends the user's cookies if the session cookie isn't `SameSite=Lax`
or stricter. Probe: a request with `Origin: https://evil.example` and `Sec-Fetch-Site: cross-site` returns **200**.

> **Fixed**, but only for bodies an HTML form can send (form-encoded, multipart, `text/plain`, none). A
> cross-origin JSON call needs a CORS preflight, so a `cors_middleware` setup keeps working. JSON is now
> detected by MIME type, so `text/plain; x=json` is no longer parsed as JSON. `X-Forwarded-Host` counts as the
> host behind a proxy. `csrf_verifier` still applies to RPC only.

**Fix.** For unsafe methods (POST/PUT/PATCH/DELETE), refuse with 403 when the browser says the request is
cross-site (`Sec-Fetch-Site: cross-site`), or when `Origin` doesn't match the `Host`. Same-origin form posts and
non-browser clients (curl, server-to-server, which send neither header) still work. A configured
`Config.csrf_verifier` takes over this check.

## 10. RPC keyword arguments skip type coercion and accept undeclared names — Low

When a server function has keyword parameters, `ServerRegistry._call_with_params` spreads a trailing dict argument
from the client as `**kwargs` as it is:
- Keyword values are not coerced by their annotations, as positional ones are: `count: int` can receive a dict.
- Names the function doesn't declare reach Python, so `{"__class__": 1}` causes a `TypeError` that is sent back as
  a 500 with its message (see #11).
- Extra positional arguments are not refused either.

*First assessment, corrected:* the first draft rated this Medium, as "the client can override keyword-only
server-side defaults", with the probe `def save(text, *, owner_id=0)` called with `{"owner_id": 999}`. That isn't a
vulnerability. Every parameter of a server function is client input, positional or keyword, because the browser
code that calls it can be changed. A value such as an owner id must come from the server (`auth_resolver`, the
session), never from a parameter.

**Fix.** Keep only keyword names that the function declares, unless it takes `**kwargs`. Coerce them with the same
annotations as positional arguments. Reject unknown names with a 400. Accept at most as many positional arguments
as the function declares, unless it has `*args`.

> **Fixed** as planned. With `**kwargs`, names must be identifiers and may not repeat a positional parameter.

## 11. Internal exception messages are sent to the client — Medium

`App._route_request` answers any uncaught exception with `{"error": str(exc)}`, and RPC batches do the same per item.
SQL errors, file paths, `TypeError`s from user input, and anything a library puts in an exception message
therefore reach the browser. Probe: `RuntimeError("password=hunter2 at /srv/app/secret.py")` comes back verbatim.

> **Fixed** as planned. The traceback is logged to the `lyn` logger. Errors raised in middleware are handled
> the same way, and batch items that aren't dicts get a 400.

**Fix.** A 500 answer says `"Internal Server Error"`, and the exception is logged with its traceback. The real message is
shown only when `Config.debug` is true, which `lynpy serve` (hot reload) turns on. `RpcError`, `ValidationError`
and `AuthError` keep their messages, because they are written for the client.

## 12. No request body size limit — Medium

`Request.from_wsgi` reads all of `wsgi.input`, with no length at all when `CONTENT_LENGTH` is missing. `App.asgi`
joins every chunk, and the dev server reads whatever `Content-Length` says. A single request can make the process
buffer gigabytes. Probe: 64 MiB buffered without complaint.

> **Fixed** as planned. The dev server answers 413 without reading the body and closes the connection. A
> non-numeric `Content-Length` gets a 400.

**Fix.** `Config.max_body_bytes` (default 16 MiB). An oversized request gets a 413, enforced before reading in WSGI
and in the dev server, and while streaming in ASGI.

## 13. CR/LF in a redirect URL or header value splits the response — Medium

`Response` stores header values as given, and the dev server writes them with `send_header`, which doesn't check
them. `Page.redirect("/next?u=" + to)`, where `to` is a route parameter, injected `Set-Cookie: pwn=1` into a real
response from `DevServer`. Probe: the response headers contain `Set-Cookie: pwn=1`. Some WSGI servers reject such
headers, but the dev server and `AppTester` don't.

> **Fixed.** `App` checks every response's headers before sending, so a bad header from a handler or middleware
> becomes a 500, never a split response. `to_wsgi`, `to_asgi` and the dev server check them too.

**Fix.** `Response` refuses CR, LF and NUL in header names and values. `Response.redirect` and `Page.redirect`
percent-encode them instead.

## 14. `Model.create` / `update_by_id` accept any column (mass assignment) — Medium

`Model.create(attrs)` inserts every key it is given. `quote_ident` also strips everything that isn't `[A-Za-z0-9_]`,
so a key like `" is_admin"` or `"is_admin;"` gets past an app-level `if "is_admin" in data` check and still writes
`is_admin`. The same goes for `"IS_ADMIN"`, because SQLite column names ignore case. Probe: `User.create({"name": "eve", " is_admin": 1})` stores `is_admin = 1`.

> **Fixed**, closed by default as in Lyn PHP's feedback #3 #20: `guarded` defaults to `("*",)`, so a model that
> sets neither list raises `Db.Error` on `create()` / `update_by_id()`, and `guarded = ()` reopens it. Keys
> are compared after normalization and case-folding. The test model and the doc example now declare `fillable`.
> The query builder is unchanged.

**Fix (first plan).** `Model.fillable` (allow-list) and `Model.guarded` (deny-list, default `("id",)`), both compared after the same
normalization `quote_ident` applies. Guarded or non-fillable keys raise `DbError` instead of being dropped
silently. Two keys that name the same column also raise.

## 15. Transactions on DB-API connections commit every statement — Medium

`Connection.execute` calls `native.commit()` after every statement, even inside `transaction()`. A transaction on
PostgreSQL or MySQL therefore isn't atomic: a failure halfway leaves the first half committed. Probe (SQLite through
the DB-API path): a row inserted before the exception is still there after the rollback.

> **Fixed.** Nested `transaction()` blocks join the outer one.

**Fix.** Track the transaction state for DB-API connections too, and commit only at the end of `transaction()`.

## 16. `UploadedFile.validate()` trusts the client's MIME type — Medium

`allowed_types=["image/*"]` compares against the `Content-Type` the client wrote in the multipart part, and
`extensions=` against the client's filename. An HTML file sent as `avatar.png` / `image/png` passes both. If it is
then served from the app's origin, it can run script there (stored XSS). Probe: `<html><script>…` passes
`validate(allowed_types=["image/*"], extensions=["png"])`.

> **Fixed** as planned. Content that is HTML, SVG or XML is refused unless that type is listed by its exact name,
> not through `image/*`. Text with script-like markup counts as HTML. A file declared as an image whose bytes
> are no known image format is refused. `filename` is reduced to a bare name (either slash, control characters,
> leading dots).

**Fix.** `UploadedFile.detected_type` sniffs magic bytes for common formats: PNG, JPEG, GIF, WebP, PDF, ZIP, MP4,
SVG, HTML and plain text. `validate(allowed_types=…)` checks the detected type when it is known, and refuses a
file whose content is HTML or SVG unless that type is explicitly allowed. `UploadedFile.safe_name()` gives a
random stored name with an extension that fits the detected type.

## 17. Other hardening and robustness gaps — Low

- **Island state JSON** escapes only `</`. A string holding `<!--<script>` puts the parser in its "double escaped"
  state, so the island's `</script>` no longer ends the block, and the page after it is swallowed. Probe confirmed. Fix:
  escape `<`, `>`, `&`, U+2028 and U+2029 as `\uXXXX`.
- **Static files** serve dotfiles (`public/.env`, `public/.git/…`); probe: `/.env` returns 200. A NUL byte in the path
  causes a 500. Fix: refuse any path segment that starts with `.` (except `/.well-known/`) and any path with a NUL.
- **CSRF cookie**: `_lyn_csrf` is not `HttpOnly`, and a value supplied by the client is echoed into the page
  without validation. That allows cookie tossing from a sibling subdomain. Fix: `HttpOnly`, `Secure` on HTTPS, and
  a new token unless the cookie is 32 hex characters.
- **Passwords**: PBKDF2-SHA256 at 100 000 iterations, below the current OWASP guidance of 600 000, and there is no way to
  upgrade old hashes. Fix: default 600 000, and add `Auth.needs_rehash(stored)`.
- **Attributes**: SSR renders `onclick={expr}` (lowercase, so not an event binding), `<iframe srcdoc={expr}>` and
  `<object data={expr}>` as they are. Probe `attrs.py`: all three come out runnable. Fix: compile error for
  lowercase `on*` with an expression; `srcdoc` only from `raw_html(...)`; `data` sanitized as a URL. The same goes for
  `lyn.js`.
- **Rate-limit buckets** grow without bound, one per IP and function, and are never evicted. Fix: prune empty
  buckets and cap the table.
- **Job ids** are 48 bits, and `docs/queue-and-schedule.md` authorizes `job:*` for everyone, so a job's id is its
  only protection. Fix: 128-bit ids, and a doc note to authorize `job:*` per user.
- **Mail**: user-supplied display names in `"Name <addr>"` strings can add recipients with a comma. Fix:
  `Mail.address(name, email)` built on `email.utils.formataddr`, and a doc note.

> **#17 fixed:** all eight items, as listed. Island JSON uses `ComponentContext.script_json()`. Static files
> also refuse backslashes. `Auth.session_cookie()` was added for apps that set their own session cookie.
> Lowercase `on*` string literals written by the developer stay allowed. The rate-limit table prunes idle keys
> and is capped at 50 000. `docs/queue-and-schedule.md` shows a per-user `job:*` guard.

## Left as is

- Studio is still on by default under hot reload (`lynpy serve`). It is now usable only from the machine itself.
- `Auth.cors_middleware(origin="*")` still allows `X-Lyn-Rpc` from any origin. That is what a developer who
  adds a wildcard CORS middleware asked for. Without credentials, the browser sends no cookies.
- The query builder always uses `?` placeholders, which DB-API drivers with the `format` paramstyle (psycopg,
  PyMySQL) don't accept. That is a functional bug, not a security one, and is out of scope here.

## Not findings

These were checked and found sound:
- The SQL query builder binds every value and quotes identifiers.
- `RedisStore` uses length-prefixed RESP, which can't be injected.
- Cache and queue persistence use JSON, never pickle.
- `LocalDisk._safe_path` blocks traversal.
- RPC requires a custom header, which forces a CORS preflight.
- Live channels are denied unless a guard allows them.
- `RawHtml.escape` and `safe_url` match the PHP runtime.
- `EmailMessage` rejects CR/LF in headers.
- The browser runtime shared with Lyn PHP already has that project's feedback #3 fixes.
