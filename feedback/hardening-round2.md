# Hardening round 2 (H-36 to H-53)

A second security pass over lyn-python on branch `hardening-round-2` (2026-12-17), starting from `3ef44f5`. It looked for
weaknesses [round 1](hardening-baseline.md) missed. Each fix has a test in `tests/test_hardening_round2.py`. Against the
old code 67 of its 72 tests fail (three of those because the method or attribute they test didn't exist). The other 5
pass there too: they check that a new limit spares visitors behind an unlisted proxy and goes on without its store, and
pin down three things that were sound already. All pass now:

```
python3 -m unittest discover -s tests
```

## Findings

Severity is for an app in production unless it says "dev". Test names leave out the `test_` prefix.

| Item | Severity | Finding | Fix | Test |
|---|---|---|---|---|
| H-45 | High | Any account let into the admin console (say, `ability="support.console"`) could POST a role or group and give itself `*` | Access Control needs full access, or the `admin.rbac` permission and then only for permissions the caller holds (`AdminPanel._rbac_access`, `_RbacAccess`) | `h45_console_access_...`, `h45_managers_...` |
| H-48 | High | An island's page state held every prop, also those no browser code reads: `<Card user={user}/>` put the whole row (password hash, tokens) in the page's source | The compiler sends only the props the island's JavaScript reads (`keep_used_props`) | `h48_props_...` |
| H-45 | High | Guards that were accepted and never ran. `@auth(ABILITY)`, `@auth(role="admin")`, `@auth("staff", "admin")` and `@auth("")` let in everybody signed in; with two `@auth` only one counted. `@rate_limit` without arguments did nothing, and `@rate_limit(LIMIT)` meant 60 per 60 s. A guard on a `Layout` or on `NotFound`, `@auth` on a component inside a page, a named guard (`boss_only = auth("boss")`), and a guard statement with other code below it were ignored | Each guard now holds on each kind of target, or is a compile error (`Analyzer`, `Project._misplaced_guards`, `App._check_component`) | `h45_every_guard_...` (7 guards on 8 targets), `h45_guards_that_...`, `h45_a_misplaced_...`, `h45_a_guarded_layout_...` |
| H-45 | High | `@route(path, methods=METHODS)` with a constant answered to GET instead, which also skips the cross-site check | Compile error | `h45_guards_that_...` |
| H-48 | High | A component with `@auth` or `@permission`, or a helper with a decorator of the app's own, was compiled into the page when an island used it: readable by all, and shown in the browser without the check | Stays on the server | `h48_guarded_code_...` |
| H-45 | Medium | Under WSGI and ASGI, `/admin%3Fx` reached the page `/admin`, and `/files/%2570rivate` gave the handler `private`, while middleware saw another path. `/admin/` did the same on every server | Paths are decoded once, lose their trailing slash, and are matched as middleware sees them | `h45_middleware_...` |
| H-45 | Medium | The admin console skipped `Config.rpc_guard`, and `@auth` and `@rate_limit` on `Admin.register()` handlers | Checked (`AdminPanel._api_invoke`) | `h45_console_runs_...` |
| H-53 | Medium | `Permissions.grant()` during a request gave the permissions to every visitor from then on | Holds for that request | `h53_permissions_...` |
| H-38 | Medium | `Mail.deliver(to="a@x, b@y")` sent to both, so a form field could add recipients | `to` entries and `from_addr` must be one address | `h38_a_recipient_...` |
| H-48 | High | Every pure helper function of a file with an island was compiled into the page, also those only server code calls: `sign()` with an API key in it was in the page's source | Only helpers the browser code reaches are sent (`JsEmitter.emit`) | `h48_helpers_...` |
| H-53 | High | `Auth.login()` in a Flask, Django or FastAPI view that Lyn is embedded in set the user of the whole process: the next visitor was signed in as them. The answer of `current_user_resolver` was kept the same way | The integrations open a scope per request (`Auth.request_scope()`); outside a request the resolver is asked each time. Also checked with Flask 3.1, Django 6.1 and FastAPI 0.168 | `h53_login_in_a_host_app_...`, `h53_resolver_...` |
| H-36 | High | The `email` and `numeric` rules took quadratic time: 40 000 characters took 6 s, holding the GIL | Linear checks; emails over 320 characters are refused | `h36_...` |
| H-37 | High | Anyone could open any number of `live()` streams, even for channels they may not read. Under ASGI they used up the threads requests run in (40 idle streams and 2 threads: 15 s for 3 page loads) | Limits per process and client, own thread pool for streams, a stream without an allowed channel ends at once | `h37_live_streams_...`, `h37_idle_streams_...`, `h37_stream_without_...` |
| H-53 | High | A permission answer was kept for the life of the process: a role taken away in one worker stayed in force in the others | Kept for one request | `h53_role_taken_away_...` |
| H-53 | Medium | An admin session carried its role for 24 hours. A demoted, deleted or password-changed account kept its access; so did a changed `LYN_ADMIN_PASSWORD` | The session is tied to its credential and the row is read again (`AdminPanel._recheck`); localhost quick sign-in tokens are refused in production | `h53_admin_session_...`, `h53_env_login_...`, `h53_dev_login_...` |
| H-53 | Medium | No way to end all of a user's sessions | `Auth.revoke_user_sessions(id)` | `h53_all_sessions_...` |
| H-47 | Medium | `Cache.flush()` (the docs' own admin action) deleted the list of logged-out sessions, which made them valid again | `flush()` keeps refusals | `h47_flush_...` |
| H-47 | Medium | `FileStore` truncated files before writing: a reader in between found nothing, so a logged-out session passed. `increment` lost counts (4 processes x 200 gave 7) | Atomic replace, lock between processes, new `add()` | `h47_file_store_...`, `h47_add_...` |
| H-47 | Medium | `RedisStore` read a closed connection as "no such key", so a revoked session passed. A TTL below 1 s meant forever | Both are handled: an error, and `PX` milliseconds | `h47_redis_...` |
| H-47 | Medium | Worker processes sharing `Queue.use_directory()` each ran every job, and `unique_key` didn't hold between them | Jobs are claimed under a lock, after reading what other processes wrote | `h47_each_job_...`, `h47_unique_key_...` |
| H-47 | Medium | A signed mesh call could be replayed once to each worker process | Nonces are also kept in `Cache` | `h47_mesh_call_...` |
| H-47 | Medium | Rate and login limits counted per process, also with a shared `Cache` store: N workers allowed N times as much | Counted in a file or Redis store too; per process when that store is down | `h47_limits_hold_...`, `h47_limits_go_on_...` |
| H-47 | Low | `@rate_limit` windows over an hour (and longer login windows) were dropped early while the app was busy | Each key keeps its own window | `h47_a_short_limit_...` |
| H-47 | Low | `MemoryStore` never dropped expired entries nobody read again | Pruned on writes | `h47_memory_store_...` |
| H-45 | Medium | Login tries were limited per address only, and each IPv6 address counted alone | 30 tries in 15 minutes per account; IPv6 counts by /64, in `@rate_limit` too | `h45_guesses_...`, `h45_ipv6_...` |
| H-45 | Medium (dev) | The localhost quick sign-in trusted any Host when `LYN_ADMIN_PASSWORD` was set: a website whose name resolves to 127.0.0.1 could list the admins and sign in as one | Needs a local host name | `h45_quick_sign_in_...` |
| H-45 | Medium (dev) | In a console without `ability`, `guard` or `authenticate`, every account in the `users` table could sign in. Production refuses to start that way, unless `LYN_ADMIN_PASSWORD` is set, and then only that login works | Only administrators | `h45_ordinary_account_...` |
| H-45 | Medium | The RBAC inspector returned the user's whole row but the password (API tokens, TOTP secrets) | Only id, name, email and role | `h45_inspector_...` |
| H-40 | Medium | A failed job's exception text (a DSN, SQL) went to the visitor waiting for it | Generic text in production, unless it is an `RpcError` | `h40_job_failures_...` |
| H-44 | Medium | The admin console's CSV export wrote cells a spreadsheet runs as formulas | Such cells get a leading `'` | `h44_...` |
| H-49 | Medium | `NaN` and `Infinity` in JSON or form values passed every price, `min` and `max` check; a list passed `email`; `10**400` gave a 500 | Strict JSON, finite floats, type checks in `validate()` | `h49_...` |
| H-39 | Medium | Pages hold a visitor's CSRF token but had no `Cache-Control`, so a CDN could serve one visitor's page to others | `private, no-cache` on pages and on endpoint answers to requests with credentials; `no-store` on RPC and errors | `h39_...` |
| H-37 | Medium (dev) | The dev server ignored `Transfer-Encoding`, duplicate `Content-Length` and bare CR, so a body ran as a second request. No timeouts, no connection limit | Such requests are refused; deadlines for headers and body; 256 connections, 64 KB of headers | `h37_dev_server_...` |
| H-37 | Medium | A `live()` stream whose client stopped reading kept every later event in memory | The queue holds 1000 events, then the stream ends | `h37_a_live_client_...` |
| H-37 | Low (dev) | The connection limit could be more than the files the process may open | Half of that at most | `h37_connection_limit_...` |
| H-36 | Low | `FileStore` never deleted expired files nobody read again | Pruned on writes, once a minute | `h36_file_store_...` |
| H-37 | Low | Under a WSGI server that doesn't end the input stream (`wsgiref`), a request without a length blocked its thread | No length and no `wsgi.input_terminated`: no body | `h37_wsgi_request_...` |
| H-37 | Low | An odd `since` (`²`, 5000 digits) gave a 500 | 400 | `h37_odd_live_cursor_...` |
| H-46 | Low | App-wide CORS also opened the admin console: in development another site could read the sign-in page's list of admin accounts | CORS headers are removed there, as in Studio | `h46_...` |
| H-50 | Low (dev) | A component demo left its deleted temporary folder on `sys.path`. Where /tmp is shared, another user could create it again and have their modules imported | Removed afterwards | `h50_...` |
| H-43 | Low (dev) | Component install wrote through a symlink, and downloads followed redirects to any https host, or to another owner's repository | Refused | `h43_...`, `remote_registry_edges_...` |
| H-43 | Low (dev) | `lynpy new .` in an existing app overwrote `lyn.json`, the layout and the home page | Existing files are kept | `h43_new_...` |
| H-40 | Low | A line break in a mail subject could forge a log line | Control characters are escaped | `h40_mail_log_...` |
| H-38 | Low | A header name ending in a newline, and `;` in `Auth.session_cookie()` arguments, were accepted | ValueError | `h38_...` |
| - | Low | A live guard that raised was asked again without the channel name, and could then allow it | Denied | `live_guard_...` |
| - | Low | `/admin%0A` matched the route `/admin`, past a middleware comparing the path | Routes match the whole path | `route_patterns_...` |
| - | Low | A short `LYN_SERVICE_SECRET` was accepted (left open in round 1) | 32 bytes at least, in production | `short_mesh_secret_...` |
| H-52 | Medium | The wheel installed a top-level `runtime/` folder in site-packages. Another package with a folder of that name could overwrite the JavaScript sent to visitors, without a warning from pip | Installed as `lyn/runtime/dist` | `h52_everything_...` |
| H-52 | Low | CI actions were named by tag, and checkout left its token on disk | Pinned to commits, `persist-credentials: false` | `h52_ci_...` |
| H-48 | Low | Browser runtime: a form in `html={...}` content with a control named like a DOM property (`<input name="getAttribute">`) stopped every island of the page; an element with the id `__lynZ` became the store of `z_index` | Ported from lyn-php (`runtime/*.js`). Its other fixes there, for pages swapped in while navigating and for clicks inside rows, came along but can't be reached here: pages are always loaded whole, and rows have their own listeners | `browser_runtime_html_content_...` (the z-index store has no test) |

## Checked, nothing to fix

- H-41: cache, queue, sessions and signed URLs are JSON. No pickle or marshal; `exec` runs only the project's own source.
- H-42: no child processes in `lyn/`.
- H-50: `.lyn-cache/compiled` is written but never loaded.
- H-51: no URL is built from the Host header.
- The current user and page state live in contextvars, reset after each request, under WSGI and ASGI.
- A signed-in user of the app doesn't get into an admin console that has no ability (`h45_app_users_...`).
- Another request's writes wait for an open transaction, and don't join it (`h47_writes_of_others_...`).
- A number of 1 000 000 digits in JSON is refused within 2 ms. Database errors aren't shown to visitors in production.
- `X_Forwarded_For` (with underscores) doesn't replace the real header in the dev server or under ASGI. Under WSGI the
  server has to drop it, as gunicorn does.
- `Auth.login()` at startup signs no visitor in (`h53_a_login_at_startup_...`), and there is no impersonation function.
- RPC checks guards before a `@service` call is signed and sent. Each call of a batch is checked.
- A live stream ends after 30 s at most, and the next one asks the channel guards again.
- Multipart bodies of 15 MB with 60 KB boundaries or 2 million header lines take 0.2 s at most.
- `Queue.retry_failed()` takes failed jobs only. Session revocations are a file each, so none get lost.
- The component registry's default is `lynjsx/python-components`; nothing points to the old GitHub organisation.
- Studio has no SQL runner. `where(col, value)` never reads the value as an operator, and an unknown operator means `=`.
- Only `RawHtml` objects count as trusted HTML, so posted JSON can't pass for it.
- Style maps escape `;`, `{` and `}` in values. SMTP parameters can't be added through an address.
- `Auth.cors_middleware()` sends one fixed origin, so no `Vary` is needed. The Flask, Django and ASGI adapters pass on
  Lyn's headers. No `traceparent`, webhooks or WebSockets here.
- Admin and Studio JavaScript escape what they show. Component demos run in a sandboxed frame.
- Installs from GitHub are pinned to a commit and checked against the lock file.

## Upgrade notes

- **Access Control** in the admin console answers 403 to accounts without full access or the `admin.rbac`
  permission (see `docs/admin.md`). If your admins have a role of another name, give them `*` or `admin.rbac`, or define
  a gate: `Auth.define_gate("*", lambda user: ...)`.
- **Guards that couldn't work are compile errors** (see "What a guard covers" in `docs/auth-and-middleware.md`). Run
  `lynpy check` before you deploy, and look at each target it names: until now it was public, or less protected than it
  looked.
- **Guards on a `Layout`** now hold for its pages, and `@auth` on a component leaves it out for others, also through
  `Project.render_component()`, the Flask and Django helpers and `Mail.deliver_component()`.
- **Guarded or decorated components and helpers** aren't in browser code. Used in a block the browser re-renders, such
  a component disappears on the first update, and such a helper makes the update fail. Render them outside it.
- **`req.path`** is decoded in the dev server too, as under WSGI and ASGI. `%2F` in a path parameter separates segments
  there now. `req.path` has no trailing slash, also for middleware, and parameters are decoded once. Non-ASCII paths under WSGI arrive as UTF-8.
- **`Mail.deliver(to="a@x, b@y")`** raises ValueError: pass a list.
- **`Config.rpc_guard`** is also asked for calls from the admin console, with the function's name (the id, for
  `Admin.register`).
- **`lynpy ui:*`** doesn't follow a repository that moved to another name or owner: use the new name.
- **`Permissions.grant()`** in a request holds for that request only.
- **A development console** without `ability`, `guard` or `authenticate` takes only accounts with an admin role, or the
  `admin` or `*` permission. Its quick sign-in needs `localhost`, `*.localhost`, an IP address or a name in
  `allowed_hosts` in the address bar.
- **Flask, Django, FastAPI**: `Auth.login()` in a view holds for that request. Code that relied on it staying needs a
  session of its own. Call `mount_fastapi` after adding your own middleware. Django without
  `DjangoAdapter.middleware()` needs `with Auth.request_scope():` around the view's work.
- **`current_user_resolver`** is asked on every `Auth.user()` outside a request, so let it be cheap there.
- **Helper functions** no island calls are no longer in `__pe.fn`. Handwritten JavaScript that calls one needs its own
  copy, or an island that uses it.
- **Admin sessions** end when the account's password changes or its row is deleted, and take the role from the database.
- **Login** to the console is refused for up to 15 minutes after 30 failed tries on one account, also for its owner.
- **Props**: `data-pe-state` holds only props the island's own code reads. Scripts of yours that read others from there
  need them passed another way.
- **`live()` streams**: at most 200 per process and 20 per client (`max_live_streams`, `max_live_streams_per_client`).
  The framework's own browser code polls and isn't affected.
- **`Cache-Control`** is now set on pages, RPC, errors, and endpoint answers to requests with a cookie or
  `Authorization`. Set the header yourself where a CDN should cache.
- **JSON** with `NaN`, `Infinity` or `1e999` is invalid. `validate()`: `email` needs a string of at most 320 characters,
  and `min` / `max` count a list's items.
- **Jobs**: in production `job_progress()` gives `Internal Server Error` for a failed job. Raise `RpcError` for a message
  visitors should see.
- **Mesh**: `LYN_SERVICE_SECRET` needs 32 bytes in production. Nonces go to the `Cache` store, so mesh calls fail while a
  Redis store is down.
- **Cache**: `flush()` keeps revoked sessions and nonces. `RedisStore` raises `ConnectionError` when the server hangs up,
  and a TTL of 0 or less deletes the key. `FileStore` and `Queue.use_directory()` folders get a `.lock` file.
- **Queue**: processes sharing a folder see each other's jobs. Files deleted there are forgotten. Restart all of
  them together: a process still on the old version doesn't announce its changes to the others, nor does a script that
  writes job files itself.
- **Rate limits** count an IPv6 /64 network as one client. With a file or Redis store as `Cache`, `@rate_limit` and login
  limits hold for all processes together, in fixed windows, and `Cache.flush()` doesn't reset them.
- **`live()` streams** end when the client leaves 1000 events unread. An `EventSource` reconnects by itself.
- **`lynpy new`** keeps files that exist.
- **`Auth.session_cookie()`** raises ValueError for a name, token or `same_site` that isn't valid in a cookie.
- **Dev server**: chunked request bodies get a 501.
- **WSGI** servers must set `CONTENT_LENGTH` or `wsgi.input_terminated` for a body to be read (gunicorn, waitress,
  mod_wsgi and Werkzeug do).
- **Packaging**: the browser files are in `lyn/runtime/dist`, no longer in a top-level `runtime/dist`.

## Left open

- A page that calls a guarded function while it renders isn't checked: guards are for calls from outside. The docs say so.
- `permission="..."` on an element the browser re-renders hides it, but its markup is in the page's JavaScript.
- `headers={"Cc": ...}` and `Bcc` in `Mail.deliver()` may still hold several addresses.
- With the default memory store, rate and login limits still count per process. Stream limits always do.
- A streamed Flask or Django response runs after its view's scope, so `Auth.user()` in the generator doesn't see a
  login made in the view.
- Handlers of one ASGI app that open `Db` transactions in coroutines on the same thread would share one. Lyn's own
  requests run in threads and aren't affected.
- Native database drivers put values in some error messages, and those go to the log.
- The login limit per account lets an attacker keep an admin out of the console. Use `allowed_hosts`, a VPN or a `guard`
  where that matters.
- `Permissions` answers are read from the database on every request that checks one.
- Admin sessions from `authenticate=` can't be rechecked, only revoked.
- An admin session made before the upgrade isn't tied to its credential. It ends after 24 hours at most.
- On Windows `FileStore` and the job queue lock between threads only, not processes.
- Jobs marked `running` when a worker dies stay that way, as before.
- A prop the browser code does read is sent whole, also when it reads one field of it.
- From round 1: `X-Forwarded-Proto` is believed from anyone, and live guards count any truthy answer as a yes.
