# Hardening baseline (H-01 to H-35)

The cross-port hardening baseline applied to lyn-python on branch `common-hardening` (2026-12-16, uncommitted).
The baseline is the union of the fixes that landed in at least one Lyn port. This repo had already been through
[feedback #1](feedback1.md), so many items were met before this pass.

"Before" is the state on `main` at `04820be`. Every Gap below is fixed and has a test in
`tests/test_hardening_baseline.py` (22 tests). All 22 fail or error against the old code and pass now. The full
suite went from 130 to 152 tests, all passing on Python 3.13 and 3.15:

```
python3 -m unittest discover -s tests
```

The runtime JS tests run inside that suite through Node (`test_05_*`, `test_h25_runtime_*`, the UI kit browser
tests). `runtime/dist` was rebuilt with `npm run build`; only `lyn.js` and `manifest.json` changed.

**Totals before this pass:** 10 Met, 23 Gap, 2 N/A.

| # | Item | Before | What changed | Test |
|---|---|---|---|---|
| H-01 | Dev tools off in production, loopback only, no cross-site, no CORS | Gap: Studio could be on in production (`"studio": true`); no Origin / Sec-Fetch-Site check; an app-wide `cors_middleware` added CORS headers to Studio; `/_lyn/hmr` answered in production; the dev admin console (loopback mode) answered through a reverse proxy on the same machine | `Config.studio_enabled()` is False in production (`lyn/config.py`). `Studio.allows()` refuses a cross-site `Sec-Fetch-Site` and an `Origin` that isn't the Host, including `null` (`lyn/studio.py`). `App._add_security_headers` strips `access-control-*` from Studio responses (`lyn/http/app.py`). HMR is off in production. The dev admin console refuses proxy headers (`AdminPanel._dev_peer_ok`) and is never enabled in production (`App._enable_dev_admin`) | `test_h01_studio_and_dev_tools`, `test_h01_dev_admin_refuses_requests_through_a_proxy` |
| H-02 | No debug output in production | Gap: `"debug": true` or hot reload put exception messages in 500 answers in production | `Config.debug_enabled()` is False in production (`lyn/config.py`) | `test_h02_no_exception_details_in_production` |
| H-03 | No default secret; >= 32 bytes in production | Gap (part): no default secret since feedback #1, but any length was accepted | `Auth.secret()` raises in production for a secret under 32 bytes (`lyn/auth.py`) | `test_h03_short_secret_refused_in_production` |
| H-04 | Health endpoint hides versions | N/A: there is no health endpoint. Versions appear only in loopback-only Studio and in the authenticated admin schema | None | None |
| H-05 | Default security headers, HSTS opt-in | Gap: only `nosniff` on pages and assets; `Auth.security_headers_middleware()` was opt-in | Every response gets `X-Content-Type-Options`, `X-Frame-Options: SAMEORIGIN`, `Referrer-Policy`, `Cross-Origin-Opener-Policy: same-origin` unless it sets its own. `Config.security_headers` overrides or removes them. HSTS is sent on HTTPS in production, or as `Config.hsts` says (`lyn/config.py`, `App._add_security_headers`) | `test_h05_default_security_headers` |
| H-06 | Body, JSON, form limits | Gap (part): a 16 MiB body limit existed, but there was no JSON size or depth limit and no form field or multipart part count limit | `Config.max_json_bytes` (1 MiB) gives a 413 for larger JSON bodies. JSON nested deeper than 64 levels reads as invalid. More than 1000 form fields or multipart parts give a 413 (`lyn/http/request.py`, `lyn/http/app.py`) | `test_h06_request_limits` |
| H-07 | CSRF on state-changing requests | Met: endpoints refuse cross-site form, multipart and text bodies (feedback #1 #9); RPC needs `application/json` plus a custom header, so it needs a preflight; Studio and Admin need custom headers and check the origin | None | Existing `test_09_*` |
| H-08 | CR/LF/NUL in headers | Met (feedback #1 #13) | None | Existing `test_13_*` |
| H-09 | Open redirects | Gap: `Response.redirect` and `Page.redirect` sent any URL, including `//evil.example` and `/\evil.example`. `//host/path` and absolute-form targets did not route as `/path` (checked) | `Response.redirect` raises `ValueError` for a URL with a host or scheme unless `allow_external=True`. `Page.redirect(..., allow_external=True)` passes the flag through (`lyn/http/response.py`, `lyn/runtime/page.py`, `lyn/project.py`). Login redirects (developer-configured) pass the flag | `test_h09_redirects_stay_on_site` |
| H-10 | Static files | Gap (part): dotfiles, `..`, backslash and NUL were already refused, but a symlink in `public/` could serve a file from outside it | `App._try_static` compares real paths (`lyn/http/app.py`) | `test_h10_static_files_stay_in_public` |
| H-11 | Session cookies, rotation, logout | Gap (part): cookies were HttpOnly + SameSite=Lax, but tokens couldn't be ended before expiry, the admin console's logout only cleared the cookie, and Secure depended on HTTPS being detected | Tokens carry a random `_sid`, so each login makes a new token. `Auth.revoke_session()` stores the id in `Cache` until expiry, and `decode_session` checks it. Admin logout revokes the admin token. Admin and CSRF cookies are Secure in production (`lyn/auth.py`, `lyn/admin_panel.py`, `lyn/http/app.py`) | `test_h11_session_revocation_and_cookies` |
| H-12 | Client IP from trusted proxies only | Gap: `X-Forwarded-For` was never trusted, which was safe, but there was no trusted-proxy setting. Behind a proxy every visitor shared one rate-limit bucket | New `Request.client_ip`. It reads `X-Forwarded-For` right to left only when the socket peer is in `Config.trusted_proxies` / `LYN_TRUSTED_PROXIES`, and stops at a malformed entry (`lyn/http/request.py`, `lyn/config.py`) | `test_h12_client_ip_from_trusted_proxies` |
| H-13 | Guards fail closed, same on pages, RPC, endpoints | Gap: `@auth` and `@rate_limit` on page components were ignored (a guest saw an `@auth("admin")` page). **Also found:** `Auth.login()` set a process-wide user. After one admin console login, every later anonymous request on any thread passed `@auth` as that admin. The `current_user_resolver` result was also cached process-wide | Pages enforce `check_auth` (guests are redirected to the login page, others get 403) and `@rate_limit`. `App` opens an Auth request scope (`Auth.begin_request` / `end_request`): inside it, `login`, `set_user` and `logout` change only that request's user, and the resolver is cached per request (`lyn/auth.py`, `lyn/http/app.py`) | `test_h13_pages_enforce_auth_and_rate_limit`, `test_h13_login_in_one_request_does_not_leak_into_others` |
| H-14 | Rate limiting bounded, on trusted IP | Gap (part): the RPC/endpoint limiter was bounded, but the admin login limiter kept one bucket per IP forever | Admin login limiter capped at 10 000 keys (idle ones dropped first). Both limiters key on `client_ip` (`lyn/admin_panel.py`, `lyn/runtime/server_registry.py`) | `test_h14_admin_login_limiter_is_bounded`, `test_h12_*` |
| H-15 | Password hashing | Gap (part): PBKDF2 at 600 000 iterations, but the admin console's dummy hash for unknown users used 10 000, so timing showed which accounts exist. Any iteration count in a stored hash was honoured. No rehash on login | Dummy hash at the default cost. `verify_password` refuses counts outside 1 000 to 10 000 000. Admin login rehashes a DB user's password when `needs_rehash` (`lyn/auth.py`, `lyn/admin_panel.py`) | `test_h15_password_hashing` |
| H-16 | Constant-time compares, CSPRNG | Gap (part): every compare was `hmac.compare_digest` and all randomness came from `secrets`, but comparing `str` values raised `TypeError` (a 500) on a non-ASCII signature or password | All compares are done on bytes (`lyn/storage.py`, `lyn/service.py`, `lyn/auth.py`, `lyn/admin_panel.py`) | `test_h16_constant_time_checks_never_raise` |
| H-17 | Token purpose and expiry | Met: session, admin session and storage keys are derived per purpose and expire. There are no reset or OAuth-state tokens | None | Existing `test_02_*` |
| H-18 | Mesh signatures | Gap (part): signatures were verified, with a timestamp, a nonce cache and a 503 without a secret (feedback #1 #4), but they covered only the body | The signature covers `"POST <rpc path>\n" + body` (`lyn/service.py`, `lyn/http/app.py`) | `test_h18_mesh_signature_binds_method_and_path` |
| H-19 | Live channels default-deny | Met: unguarded channels are denied, no channel list means no events, and `job:*` needs an app guard | None | Existing |
| H-20 | OAuth email verification, state | N/A: there is no OAuth login flow, only `pkce_pair()` and `oauth_authorize_url()` URL helpers | None | None |
| H-21 | Mass assignment | Met (feedback #1 #14, closed by default) | None | Existing `test_14_*` |
| H-22 | SQL | Met: values are bound, identifiers quoted, operators allow-listed, transactions are real on DB-API (feedback #1 #15), and `sqlite3` refuses NUL in SQL text | None | Existing `test_15_*` |
| H-23 | Validation | Gap: `min`/`max` compared string length even on `integer` fields (`"100"` passed `integer\|max:10`), and an unknown rule (a typo) passed silently | With `int`/`integer`/`numeric`, `min`/`max` compare the number. New `numeric` rule. Unknown rule names raise `ValueError` (`lyn/runtime/helpers.py`, `docs/endpoints.md`) | `test_h23_validation_rules` |
| H-24 | RPC argument coercion | Met (feedback #1 #10). Server functions get only the arguments a call sends; island state holds only `state()` values | None | Existing `test_10_*` |
| H-25 | URL attributes | Gap (part): `javascript:`/`vbscript:` were blocked on 9 attributes, but `srcset`, `ping`, `background`, `longdesc`, `manifest`, `dynsrc` and `lowsrc` weren't checked, and `data:image/*` was allowed on `href`, `action` and `data` too | Those attributes are added. Every URL in `srcset`/`ping` is checked. `data:image/*` is allowed only on `src`, `poster` and `srcset`. Done the same way in `RawHtml.safe_url_attr` (`lyn/runtime/raw_html.py`) and `safeUrlAttr` (`runtime/lyn.js`, dist rebuilt). `on*`/`srcdoc` were already compile errors (feedback #1 #17) | `test_h25_url_attributes`, `test_h25_runtime_url_attributes_match` (Node) |
| H-26 | Prototype pollution | Met (feedback #1 #5, `py.js`; `lyn.js` shared with PHP) | None | Existing `test_05_*` |
| H-27 | Island JSON, bad UTF-8 | Gap (part): the JSON escaping was done (feedback #1 #17), but a lone surrogate in page data (Python's form of invalid UTF-8) made the page a 500 | Response bodies encode with `errors="replace"` (`lyn/http/response.py`) | `test_h27_lone_surrogates_do_not_500` |
| H-28 | SMTP | Met: TLS required for AUTH, certificates verified (feedback #1 #6), `EmailMessage` rejects CR/LF in headers, `Mail.address()` quotes display names, and `smtplib` dot-stuffs and normalizes bare LF | None | Existing `test_06_*` |
| H-29 | Upload names and types | Met (feedback #1 #16: content sniffing, `safe_name()`, sanitized `filename`) | None | Existing `test_16_*` |
| H-30 | Storage paths, modes, URL expiry | Gap (part): `..` was blocked and signed URLs expire, but a symlink inside the root could lead out. Storage, cache and queue files were created with the umask (0644) | `LocalDisk` checks real paths and refuses NUL. Files are 0600 and folders 0700 by default (`file_mode=` / `dir_mode=` to change). `Cache.FileStore` and `Queue` job files are 0600 in 0700 folders (new `lyn/_fs.py`, `lyn/storage.py`, `lyn/cache.py`, `lyn/queue.py`) | `test_h30_storage_paths_and_modes` |
| H-31 | Outbound HTTP | Gap (part): TLS verification is on (stdlib default) and timeouts are set (10 s and 15 s), but S3 keys could carry `.` and `..` segments | `S3Disk` refuses `.`, `..` and NUL in keys; other characters were already percent-encoded (`lyn/storage.py`) | `test_h31_s3_keys_have_no_dot_segments` |
| H-32 | SECURITY.md | Gap: missing | Added `SECURITY.md`: GitHub private vulnerability reporting on `lynjsx/lyn-python`, supported versions, scope. No email address | None (file) |
| H-33 | Dependabot | Gap: missing | Added `.github/dependabot.yml`: pip and npm, weekly. There is no `.github/workflows`, so no github-actions entry | None (file) |
| H-34 | .gitignore | Gap (part): only `.env` and SQLite under `data/` were covered | Added `.env.*` (keeping `.env.example`), `*.pem`, `*.key`, `*.p12`, `*.sqlite`, `*.sqlite3`, `*.db`, `storage/` and coverage output. No tracked file matches the new patterns | None (file) |
| H-35 | Dependency audit | Gap: never run | `uvx pip-audit .` (pip-audit 2.10.1): no known vulnerabilities. The package has zero runtime dependencies. `npm audit --omit=dev`: 0 vulnerabilities, and 0 with dev dependencies (terser) included | None |

Docs updated: `docs/getting-started.md` (new `lyn.json` keys), `docs/auth-and-middleware.md` (page `@auth`,
`client_ip`, `revoke_session`, 32-byte secret), `docs/context.md` (`Page.redirect`), `docs/endpoints.md`
(validation rules), `docs/uploads-and-storage.md` (paths, modes), `docs/microservices.md` (signature).
One existing test changed on purpose: `tests/test_admin_panel.py` now uses a 32-byte secret, because its
production test signs sessions.

## Upgrade notes

Changes an app may notice:

- **Production** (`LYN_ENV` / `APP_ENV` = `production`): Studio, `/_lyn/hmr`, debug error messages and the
  localhost-only dev admin console are always off, whatever `lyn.json` or `hot()` says.
- **`LYN_APP_SECRET` must be at least 32 bytes in production**, or signing raises `LynError`. Make one with
  `python -c 'import secrets; print(secrets.token_hex(32))'`.
- **New default headers** on every response: `X-Frame-Options: SAMEORIGIN` and `Cross-Origin-Opener-Policy:
  same-origin` can break pages framed by another site and OAuth popups that use `window.opener`. Set
  `"security_headers": {"cross-origin-opener-policy": null}` (or the header in your response) to change them.
  In production, HTTPS responses get `Strict-Transport-Security: max-age=31536000` (`"hsts": false` turns it off).
- **JSON bodies over 1 MiB get 413** (`max_json_bytes`). Forms over 1000 fields or parts get 413. JSON nested
  more than 64 levels is treated as invalid.
- **`Response.redirect()` and `Page.redirect()` raise for another host or a scheme.** Pass `allow_external=True`
  for a deliberate one, such as an OAuth provider.
- **`@auth` and `@rate_limit` on page components are now enforced.** A page that carried them for documentation
  only will start redirecting guests to `Auth.login_redirect()`.
- **`Auth.login()` / `set_user()` / `logout()` inside a request change only that request.** Inside a request,
  `Auth.user()` no longer returns a user set process-wide (for example, by `Auth.set_user()` at boot). Use
  `Config.auth_resolver`, `Auth.configure(current_user_resolver=...)` or the session middleware. The resolver
  is called once per request instead of once per process.
- **Revoking sessions**: call `Auth.revoke_session(token)` at logout. With several processes, use a shared
  `Cache` store, or a revocation only holds in the process that made it. Tokens made before the upgrade have no
  `_sid`: they keep working until they expire but can't be revoked.
- **Rate limits behind a reverse proxy**: set `trusted_proxies` / `LYN_TRUSTED_PROXIES`. Without it, limits count
  per proxy address, as before.
- **Password hashes** with fewer than 1 000 or more than 10 000 000 PBKDF2 iterations no longer verify. Admin
  console logins rewrite a DB user's hash that is below the default 600 000 iterations (an `UPDATE` on the users
  table).
- **Service mesh**: the signature now covers method and path. Upgrade every node at once; mixed versions reject
  each other's calls (401).
- **`validate()`**: `min`/`max` on `int`/`integer`/`numeric` fields compare numbers. An unknown rule raises
  `ValueError`.
- **URL attributes**: `data:image/...` on `href`, `action`, `data` and other non-image attributes becomes
  `about:blank` (a download link built from a data URL needs a `blob:` URL instead). `srcset` and `ping` are
  checked URL by URL.
- **Storage**: `LocalDisk` files are 0600 and folders 0700. If a web server running as another user serves them,
  pass `file_mode=0o644, dir_mode=0o755`. `LocalDisk.root` is now the real path (symlinks resolved). `S3Disk`
  refuses keys with `.` or `..` segments. `Cache.FileStore` and queue job files are 0600.

## Left open

- `Request.is_secure` still believes `X-Forwarded-Proto` from any client. It only affects the requester's own
  response (the Secure flag, HSTS), and making it proxy-only would drop Secure cookies for apps behind a TLS
  proxy that haven't set `trusted_proxies`.
- RPC still accepts cross-origin calls that pass a CORS preflight (`Auth.cors_middleware(origin="*")`, as noted in
  feedback #1). Browsers send no cookies on those, so it isn't CSRF. An allow-list for credentialed
  cross-origin RPC was not added.
- `LYN_SERVICE_SECRET` has no minimum length (H-03 covers the app secret). A short mesh secret still works.
- Live channel guards count any truthy return as allowed. Lyn PHP requires `=== true`; changing this could break
  guards that return a user or a list.
- H-20: there is no OAuth callback flow to harden. An app that builds one must bind `state` to its session
  itself.
- The dev server passes the raw (undecoded) request path, unlike WSGI/ASGI servers. That is a functional
  difference (a file named with `%20` isn't served under `lynpy serve`), not a security one, so it is left as is.
- The `feedback/probes/probe.py` checks `studio-on-with-hot`, `rpc-kwarg-injection`, `rpc-error-leak` and
  `sse-nan-timeout-hangs` still print `VULNERABLE`, on `main` and on this branch alike. Feedback #1 explains the
  first three as intended behaviour. The SSE one is a probe artefact: a NaN timeout now falls back to the 25 s
  default, which is still open at the probe's 3 s check.
