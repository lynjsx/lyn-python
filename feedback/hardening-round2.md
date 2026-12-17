# Hardening round 2 (H-36 to H-53)

A second security pass over lyn-python on branch `hardening-round-2` (2026-12-17), starting from `3ef44f5`. It looked for
weaknesses [round 1](hardening-baseline.md) missed. Each fix has a test in `tests/test_hardening_round2.py`. Against the
old code 47 of its 48 tests fail (two of those because the method they test didn't exist); the 48th checks that a new
limit spares visitors behind an unlisted proxy. All pass now:

```
python3 -m unittest discover -s tests
```

## Findings

Severity is for an app in production unless it says "dev". Test names leave out the `test_` prefix.

| Item | Severity | Finding | Fix | Test |
|---|---|---|---|---|
| H-45 | High | Any account let into the admin console (say, `ability="support.console"`) could POST a role or group and give itself `*` | Access Control needs full access, or `rbac.manage` and then only for permissions the caller holds (`AdminPanel._rbac_access`, `_RbacAccess`) | `h45_console_access_...`, `h45_managers_...` |
| H-48 | High | An island's page state held every prop, also those no browser code reads: `<Card user={user}/>` put the whole row (password hash, tokens) in the page's source | The compiler sends only the props the island's JavaScript reads (`keep_used_props`) | `h48_props_...` |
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
| H-47 | Low | `@rate_limit` windows over an hour (and longer login windows) were dropped early while the app was busy | Each key keeps its own window | `h47_a_short_limit_...` |
| H-47 | Low | `MemoryStore` never dropped expired entries nobody read again | Pruned on writes | `h47_memory_store_...` |
| H-45 | Medium | Login tries were limited per address only, and each IPv6 address counted alone | 30 tries in 15 minutes per account; IPv6 counts by /64, in `@rate_limit` too | `h45_guesses_...`, `h45_ipv6_...` |
| H-45 | Medium | The RBAC inspector returned the user's whole row but the password (API tokens, TOTP secrets) | Only id, name, email and role | `h45_inspector_...` |
| H-40 | Medium | A failed job's exception text (a DSN, SQL) went to the visitor waiting for it | Generic text in production, unless it is an `RpcError` | `h40_job_failures_...` |
| H-44 | Medium | The admin console's CSV export wrote cells a spreadsheet runs as formulas | Such cells get a leading `'` | `h44_...` |
| H-49 | Medium | `NaN` and `Infinity` in JSON or form values passed every price, `min` and `max` check; a list passed `email`; `10**400` gave a 500 | Strict JSON, finite floats, type checks in `validate()` | `h49_...` |
| H-39 | Medium | Pages hold a visitor's CSRF token but had no `Cache-Control`, so a CDN could serve one visitor's page to others | `private, no-cache` on pages and on endpoint answers to requests with credentials; `no-store` on RPC and errors | `h39_...` |
| H-37 | Medium (dev) | The dev server ignored `Transfer-Encoding`, duplicate `Content-Length` and bare CR, so a body ran as a second request. No timeouts, no connection limit | Such requests are refused; deadlines for headers and body; 256 connections, 64 KB of headers | `h37_dev_server_...` |
| H-37 | Low | Under a WSGI server that doesn't end the input stream (`wsgiref`), a request without a length blocked its thread | No length and no `wsgi.input_terminated`: no body | `h37_wsgi_request_...` |
| H-37 | Low | An odd `since` (`²`, 5000 digits) gave a 500 | 400 | `h37_odd_live_cursor_...` |
| H-46 | Low | App-wide CORS also opened the admin console: in development another site could read the sign-in page's list of admin accounts | CORS headers are removed there, as in Studio | `h46_...` |
| H-50 | Low (dev) | A component demo left its deleted temporary folder on `sys.path`. Where /tmp is shared, another user could create it again and have their modules imported | Removed afterwards | `h50_...` |
| H-43 | Low (dev) | Component install wrote through a symlink, and downloads followed redirects to any https host | Both refused | `h43_...`, `remote_registry_edges_...` |
| H-40 | Low | A line break in a mail subject could forge a log line | Control characters are escaped | `h40_mail_log_...` |
| H-38 | Low | A header name ending in a newline, and `;` in `Auth.session_cookie()` arguments, were accepted | ValueError | `h38_...` |
| - | Low | A live guard that raised was asked again without the channel name, and could then allow it | Denied | `live_guard_...` |
| - | Low | `/admin%0A` matched the route `/admin`, past a middleware comparing the path | Routes match the whole path | `route_patterns_...` |
| - | Low | A short `LYN_SERVICE_SECRET` was accepted (left open in round 1) | 32 bytes at least, in production | `short_mesh_secret_...` |
| H-52 | Medium | The wheel installed a top-level `runtime/` folder in site-packages. Another package with a folder of that name could overwrite the JavaScript sent to visitors, without a warning from pip | Installed as `lyn/runtime/dist` | `h52_everything_...` |
| H-52 | Low | CI actions were named by tag, and checkout left its token on disk | Pinned to commits, `persist-credentials: false` | `h52_ci_...` |

## Checked, nothing to fix

- H-41: cache, queue, sessions and signed URLs are JSON. No pickle or marshal; `exec` runs only the project's own source.
- H-42: no child processes in `lyn/`.
- H-50: `.lyn-cache/compiled` is written but never loaded.
- H-51: no URL is built from the Host header.
- The current user and page state live in contextvars, reset after each request, under WSGI and ASGI.
- Admin and Studio JavaScript escape what they show. Component demos run in a sandboxed frame.
- Installs from GitHub are pinned to a commit and checked against the lock file.

## Upgrade notes

- **Access Control** in the admin console answers 403 to accounts without full access, `rbac.manage` or `rbac.view`
  (see `docs/admin.md`). If your admins have another role (`owner`, or a gate of your own), give them `*` or
  `rbac.manage`, or define a gate: `Auth.define_gate("*", lambda user: ...)`.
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
- **Rate limits** count an IPv6 /64 network as one client.
- **`Auth.session_cookie()`** raises ValueError for a name, token or `same_site` that isn't valid in a cookie.
- **Dev server**: chunked request bodies get a 501.
- **WSGI** servers must set `CONTENT_LENGTH` or `wsgi.input_terminated` for a body to be read (gunicorn, waitress,
  mod_wsgi and Werkzeug do).
- **Packaging**: the browser files are in `lyn/runtime/dist`, no longer in a top-level `runtime/dist`.

## Left open

- Rate limits, login limits and stream limits count per process, so N workers allow N times as much.
- The login limit per account lets an attacker keep an admin out of the console. Use `allowed_hosts`, a VPN or a `guard`
  where that matters.
- `Permissions` answers are read from the database on every request that checks one.
- Admin sessions from `authenticate=` can't be rechecked, only revoked.
- An admin session made before the upgrade isn't tied to its credential. It ends after 24 hours at most.
- On Windows `FileStore` and the job queue lock between threads only, not processes.
- Jobs marked `running` when a worker dies stay that way, as before.
- A prop the browser code does read is sent whole, also when it reads one field of it.
- From round 1: `X-Forwarded-Proto` is believed from anyone, and live guards count any truthy answer as a yes.
