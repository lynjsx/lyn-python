# Lyn Admin Console (`/_lyn/admin`)

**Lyn Admin** is a built-in, zero-dependency application admin console served at `/_lyn/admin`. It shares the exact look, dark/light theme, SVG-only iconography, and ergonomics of [Lyn Studio](studio-lsp-testing.md), while focusing on **your application's own admin endpoints, REST APIs, CSV imports, RPC functions, and granular RBAC access control** — grouped into top-level tabs and rendered automatically according to each item's declared type.

Unlike Lyn Studio (which is strictly development-only), **Lyn Admin works in both development and production** with built-in authentication, rate-limited login, CSRF verification, and per-item RBAC.

```bash
lynpy serve
# App:           http://127.0.0.1:8080
# Lyn Studio UI: http://127.0.0.1:8080/_lyn/studio
# Lyn Admin UI:  http://127.0.0.1:8080/_lyn/admin
```

---

## Built-in Interactive Documentation (Available in Every Tab)

Full interactive documentation is built right into `/_lyn/admin` and accessible from every screen:

- **Topbar `Docs` tab & pill button** (`/_lyn/admin#docs/quickstart`) — opens the searchable 9-guide Python/LynPy reference covering Quickstart & Architecture, Discovery & Live Inspector, `@admin` & Python API Reference, Groups/Tabs & interactive click-to-copy 23-icon SVG Gallery, Panel Types & Return Shapes (with live semantic badge preview), Forms/Fields & Validation, CSV Import & Export, Permissions & RBAC, and Login/Auth/Troubleshooting.
- **Fixed bottom `Documentation` dock on every tab** — keeps the `Documentation` label pinned at the bottom of the left sidebar with all 9 Docs sub-tabs right below it across Overview, Group tabs, Access Control, and Docs.
- **Contextual `Tab Docs` button in every Group Tab** — click **Tab Docs** in any group tab header (or the compact **Tab Docs** pill in the sidebar `Documentation` header) to expand an inline guide showing that tab's `Admin.group(...)` snippet, live discovery breakdown of every panel inside that tab, quick links to matching panel-type docs, and copyable boilerplate targeting that exact group.

---

## 1. Quickstart: Annotate Endpoints & RPCs with `@admin`

Attach `@admin(...)` to any `@route` endpoint, public RPC server function, or admin-only plain function inside a `.lynpy` file (`Admin`, `admin`, `Permission`, `Permissions`, `permission`, `is_allowed`, and `isAllowed` are automatically available in every `.lynpy` file):

```python
import csv
import io
from lyn.db import Db
from lyn.http.uploaded_file import UploadedFile


# 1. KPI Stats card (auto-loads on tab open)
@admin(group="Dashboard", type=Admin.STATS, title="Workspace KPIs", order=1)
@route("/api/admin/kpis")
def admin_kpis():
    """Live workspace counters."""
    return {
        "healthy": True,
        "users": Db.table("users").count(),
        "openTickets": Db.table("tickets").where("status", "open").count(),
    }


# 2. Searchable, sortable, CSV-exportable table (auto-links to group Import CSV)
@admin(
    group="Users",
    type=Admin.TABLE,
    title="All Users",
    order=1,
    columns=["id", "name", "email", "role"],
    fields={"role": {"type": "select", "options": ["admin", "lead", "member"]}},
)
@route("/api/admin/users")
def list_admin_users(role: str = "", search: str = ""):
    q = Db.table("users")
    if role:
        q = q.where("role", role)
    return {"items": q.get()}


# 3. Auto-generated typed form (admin-only function — never exposed on public /_lyn/rpc!)
@admin(
    group="Users",
    type=Admin.FORM,
    title="Create User",
    order=2,
    submit_label="Create Account",
    fields={
        "email": {"type": "email", "placeholder": "ada@example.com"},
        "role": {"type": "select", "options": ["member", "lead", "admin"]},
    },
)
@auth("admin")
def create_admin_user(name: str, email: str, role: str = "member"):
    clean = validate(
        {"name": name.strip(), "email": email.strip().lower()},
        {"name": "required|min:2", "email": "required|email"},
    )
    uid = Db.table("users").insert({**clean, "role": role})
    return {"id": uid, **clean, "role": role}


# 4. Bulk CSV Import (file dropzone + Paste CSV + live preview + Download Template CSV)
@admin(
    group="Users",
    type=Admin.IMPORT,
    title="Import Users CSV",
    icon="upload",
    order=3,
    columns=["name", "email", "role"],
    fields={"dry_run": {"type": "checkbox", "label": "Dry run (validate only)"}},
)
@auth("admin")
@route("/api/admin/users/import", method="POST")
def import_admin_users(file: UploadedFile, dry_run: bool = False):
    raw = file.text().lstrip("\ufeff")
    rows = list(csv.DictReader(io.StringIO(raw)))
    return {"dryRun": dry_run, "totalRows": len(rows), "imported": len(rows), "skipped": 0}


# 5. Destructive operational action with inline confirmation bar
@admin(
    group="Maintenance",
    type=Admin.ACTION,
    title="Prune Expired Sessions",
    confirm="Remove expired sessions now?",
    danger=True,
    submit_label="Run Prune",
)
@auth("admin")
def prune_sessions(older_than_days: int = 30):
    return {"prunedOlderThanDays": older_than_days}
```

---

## 2. How Discovery & Smart Inference Work

### 4 Ways Endpoints & RPCs Appear in `/_lyn/admin`

| Source | Item ID Prefix | Transport | How to Declare | Publicly Exposed? |
|---|---|---|---|---|
| **HTTP Endpoints** | `endpoint:METHOD:/path` | Direct HTTP `GET`/`POST`/`PUT`/`PATCH`/`DELETE` or `multipart/form-data` | Add `@admin(...)` alongside `@route("/api/...")` in a `.lynpy` file | At its `@route` URL |
| **Public RPC Functions** | `rpc:fn_name` | `POST /_lyn/rpc` | Add `@admin(...)` to a server function called from a browser event handler | Via `/_lyn/rpc` |
| **Admin-Only `.lynpy` Functions** | `admin_rpc:fn_name` | `POST /_lyn/admin/api/invoke` | Add `@admin(...)` to a plain `.lynpy` function with no `@route` and no UI callers | **Admin only** (never on `/_lyn/rpc`) |
| **Programmatic Callables** | `registered:id` | `POST /_lyn/admin/api/invoke` | Call `Admin.register("id", handler, ...)` in `app/bootstrap.py` | **Admin only** |

### Automatic Convention Discovery (`auto_discover=True`)

Even without an explicit `@admin` decorator, any `@route` endpoint or public RPC is auto-discovered when **any** of these match:

- Route path equals or starts with `/admin` or `/api/admin`, or contains `/admin/`
- Function name starts with `admin_`
- The file is in a folder called `admin` (`ui/admin/reports.lynpy`, `ui/pages/admin/...`)
- Function declares `@auth("...admin...")` (any ability containing `admin`)

Plain `.lynpy` helper functions without `@route` or UI callers are **never** guessed by convention — they only appear when explicitly decorated with `@admin(...)`.

Control discovery scope with:
- `@admin(hidden=True)` — exclude a specific route even if its URL starts with `/api/admin/`
- `app.admin(auto_discover=False)` — require explicit `@admin` decorators only
- `app.admin(include_all=True)` — surface every endpoint and public RPC in the project (except `hidden=True`)

### Metadata Auto-Inference Rules

When properties are omitted on convention-discovered items:

| Property | Inference Rule |
|---|---|
| `group` | First non-placeholder URL segment after skipping leading `api` / `admin` (e.g. `/api/admin/reports/summary` -> **Reports**); for RPCs, the source folder or stem (skipping `ui`, `api`, `actions`, `admin`); fallback **General** |
| `type` | 1) `UploadedFile` + `import\|csv\|bulk` (or `import_*`) -> `import`<br>2) `stats\|metrics\|kpi\|summary\|overview\|counts` -> `stats`<br>3) `audit\|log\|logs\|activity\|activities\|events\|feed\|history` -> `log`<br>4) `chart\|breakdown\|series\|trend\|distribution` -> `chart`<br>5) `health\|status\|info\|config\|detail\|inspect\|get_\|show_` -> `detail`<br>6) HTTP `GET` or `list_\|all_\|search_\|find_\|browse_\|fetch_` -> `table`<br>7) HTTP `DELETE` or `delete_\|remove_\|purge_\|prune_\|clear_\|reset_\|flush_\|run_\|trigger_\|dispatch_\|revoke_\|suspend_\|ban_` -> `action`<br>8) Otherwise `form` if it takes parameters, else `action` |
| `danger` & `confirm` | Auto-enabled for HTTP `DELETE` or names matching `delete\|remove\|purge\|prune\|flush\|revoke\|reset\|drop\|destroy\|ban\|suspend` |
| `title` | Humanized function name (e.g. `list_admin_users` -> **List Admin Users**) |
| `description` | First summary line extracted from the function's docstring |
| `auto_load` | `True` for `table`, `stats`, `log`, `detail`, `chart` **when no required parameter lacks a default**; `False` for `form`, `action`, `import`, `custom` |
| `ability` | Falls back to the function's `@auth("...")` ability if `@admin(ability=...)` is omitted |

---

## 3. `@admin` Decorator & Python API Reference

### `@admin(...)` (All 15 Keyword Parameters)

| Parameter | Type | Default | Description |
|---|---|---|---|
| `group` | `str` | `"General"` | Top-level tab name |
| `type` | `str` | `Admin.ACTION` | One of `table`, `stats`, `chart`, `log`, `detail`, `form`, `import`, `action`, `custom` |
| `title` | `str \| None` | `None` | Display title (defaults to humanized function name) |
| `description` | `str` | `""` | Subtitle shown on the card (falls back to docstring summary) |
| `icon` | `str` | `""` | Built-in SVG icon key (defaults to panel type icon) |
| `order` | `int` | `100` | Sort priority within its group tab (lower comes first) |
| `group_order` | `int \| None` | `None` | Optional sort priority for the group tab |
| `ability` | `str \| None` | `None` | Per-item `Auth.can(ability)` gate (hides from schema + 403 on direct invoke) |
| `fields` | `dict` | `{}` | Per-parameter UI overrides keyed by Python parameter name |
| `columns` | `list[str]` | `[]` | Preferred table column order for `TABLE`, or CSV template header columns for `IMPORT` |
| `confirm` | `str \| None` | `None` | Inline amber confirmation prompt required before executing |
| `danger` | `bool` | `False` | Renders the action/submit button in destructive red styling |
| `auto_load` | `bool \| None` | `None` | `False` keeps a `table`, `stats`, `chart`, `log` or `detail` panel from loading when its tab opens; `True` loads it although a parameter has no default. A `form`, `action`, `import` or `custom` panel never runs by itself, whatever this says |
| `submit_label` | `str \| None` | `None` | Custom submit button text |
| `hidden` | `bool` | `False` | Exclude from `/_lyn/admin` even if auto-discovery matches |

### `Admin.group(...)` & `Admin.register(...)`

Configure group tab metadata and register plain Python functions/lambdas outside `.lynpy` files in `app/bootstrap.py`:

```python
from lyn import Admin

Admin.group("Dashboard", icon="dashboard", order=1, description="Live KPIs and charts")
Admin.group("Users", icon="users", order=2, description="Accounts, roles, and CSV import")
Admin.group("Maintenance", icon="settings", order=3, description="Operational commands")

Admin.register(
    id="flush_cache",
    handler=lambda tag="all": {"flushed": tag},
    group="Maintenance",
    type=Admin.ACTION,
    title="Flush Cache",
    fields={"tag": {"type": "select", "options": ["all", "routes", "views"]}},
    confirm="Flush application cache?",
    danger=True,
    submit_label="Flush Cache",
)
```

### `app.admin(...)` Options (All 10 Parameters)

| Parameter | Type | Default | Description |
|---|---|---|---|
| `guard` | `Callable[[Request], bool] \| None` | `None` | Explicit access predicate (must return `True`) |
| `ability` | `str \| None` | `None` | `Auth.can(ability)` gate required to access `/_lyn/admin` |
| `authenticate` | `Callable[[str, str, Request], Any] \| None` | `None` | Custom login verifier returning user dict, `True`, or `None`/`False` |
| `title` | `str` | `"<name> Admin"`, or `"Lyn Admin"` when lyn.json has no `name` | Console brand title |
| `built_in_login` | `bool` | `True` | Serve built-in login page (`False` redirects guests via `Auth.login_redirect()`) |
| `require_login` | `bool \| None` | `None` | Force login in dev (`True`) or allow loopback without login (`False`); `None` auto-enables login when auth is configured |
| `auto_discover` | `bool` | `True` | Enable convention discovery |
| `include_all` | `bool` | `False` | Discover all endpoints and public RPCs |
| `allowed_hosts` | `list[str] \| None` | `None` | Host allow-list (merged with comma-separated `LYN_ADMIN_HOSTS`) |
| `prefix` | `str` | `"/_lyn/admin"` | Custom mount URL prefix |

---

## 4. Groups, Tabs & Built-in SVG Icons

- **Tab ordering**: `Admin.group(..., order=N)` takes precedence, then the lowest `group_order` among items in that group, then the lowest item `order`, then alphabetical.
- **Built-in SVG icon names (23 icons, zero emojis)**:
  `dashboard`, `users`, `tasks`, `settings`, `table`, `stats`, `chart`, `form`, `action`, `log`, `detail`, `import`, `upload`, `download`, `shield`, `database`, `mail`, `key`, `layers`, `folder`, `terminal`, `spreadsheet`, `book`.
- **Automatic group icon fallback**: when `icon` is omitted, group names containing `dash`/`over`, `user`/`team`/`member`, `task`/`audit`/`order`, `op`/`maint`/`sys`/`set`, `mail`/`notif`, or `db`/`data` automatically receive their matching SVG icon (else `folder`).

---

## 5. Supported Panel Types & Return Shapes

| Constant | Value | Default Auto-Load | Rendered UI | Expected Return Shape |
|---|---|---|---|---|
| `Admin.STATS` | `"stats"` | Yes | KPI `.stat` grid + boolean Yes/No coloring + nested sub-tables | Flat scalar dict + optional nested lists of row dicts |
| `Admin.TABLE` | `"table"` | Yes | Searchable, sortable, paginated (25/pg) table + Export/Import CSV | List of row dicts, or `{"items"\|"data"\|"rows"\|"records"\|"entries"\|"logs"\|"events"\|"users"\|"tasks"\|"results": [...]}` |
| `Admin.CHART` | `"chart"` | Yes | Proportional horizontal bar chart with share % & optional `color` | List of `{"label", "value", "color"?}` or `{"key": number}` dict |
| `Admin.LOG` | `"log"` | Yes | Chronological event/audit stream with status badges and live filter | List of log/event dicts |
| `Admin.DETAIL` | `"detail"` | Yes | Two-column key/value property inspector with formatted nested JSON | Dict |
| `Admin.FORM` | `"form"` | No | Auto-generated labeled typed form with inline HTTP `422` field errors | Any JSON value (auto-refreshes sibling auto-load panels) |
| `Admin.IMPORT` | `"import"` | No | Drag-and-drop `.csv` upload, Paste CSV toggle, live preview table, Download Template CSV, and summary stats | Summary dict (e.g. `{"dryRun", "totalRows", "imported", "skipped", "created", "errors"}`) |
| `Admin.ACTION` | `"action"` | No | Operational command card with optional `danger` styling and inline `confirm` prompt | Any JSON summary (auto-refreshes sibling auto-load panels) |
| `Admin.CUSTOM` | `"custom"` | No | Flexible executor with smart response renderer and Raw JSON toggle | Any JSON value |

### Semantic Status Badge Auto-Coloring

Table, log, stats, and detail cells automatically render semantic badges for booleans and common status keywords:
- **Green**: `active`, `completed`, `ok`, `done`, `open`, `enabled`, `pass`, `admin`, `approved`, `true`
- **Amber**: `pending`, `warning`, `warn`, `medium`, `lead`, `delayed`, `in progress`, `draft`
- **Red**: `failed`, `error`, `deleted`, `blocked`, `suspended`, `rejected`, `critical`, `high`, `false`

When a `form`, `action`, or `import` succeeds inside a group tab, read-only auto-loaded panels (`table`, `stats`, `chart`, `log`, `detail`) in the same group automatically refresh so tables and KPIs stay in sync.

---

## 6. Forms, Fields, Parameter Binding & CSV Import

### Parameter Binding by Transport

- Route placeholders (`{user_id}`) are URL-encoded into the endpoint path.
- `GET` / `DELETE` parameters bind as query-string parameters.
- `POST` / `PUT` / `PATCH` parameters bind as a JSON request body.
- `UploadedFile` parameters automatically switch the endpoint request to `multipart/form-data` (and sibling `bool`/`int`/`float` multipart fields are cleanly coerced).
- `Request` parameters are server-injected and hidden from the form UI.

### Automatic Input Type Inference

| Python Type / Parameter Name | Inferred Control |
|---|---|
| `bool` | `checkbox` |
| `int` / `float` | `number` (`step="1"` / `step="any"`) |
| `list` / `dict` | `json` (`<textarea>`, validated via `JSON.parse`) |
| `UploadedFile` | `file` (or interactive CSV Dropzone for `Admin.IMPORT`) |
| Name contains `password`, `passwd`, `secret`, `token` | `password` |
| Name contains `email` | `email` |
| Name matches `date`, `*_date`, `due_date`, `start_date`, `end_date` | `date` |
| Name matches `url`, `*_url`, `website`, `endpoint`, `webhook` | `url` |
| Name contains `body`, `content`, `description`, `notes`, `bio`, `message`, `reason`, `sql`, `json`, `payload`, `markdown`, `html` | `textarea` |
| Everything else | `text` |

Override any parameter with `fields={"param": {...}}` supporting `type`, `label`, `options` (list `["a", "b"]`, dict `{"k": "Label"}`, or `[{"value": "k", "label": "Label"}]`), `placeholder`, `help`, `default`, `required`, `min`, `max`, `step`, and `rows`.

### CSV Import Pairing

When an `Admin.TABLE` and an `Admin.IMPORT` share the same `group`, the table toolbar automatically adds an **Import CSV** button beside **Export CSV**. Setting `columns=["name", "email", "role"]` on `Admin.IMPORT` generates a **Download Template CSV** button with those headers.

---

## 7. Built-in Login, Localhost Picker & Production Security

`/_lyn/admin` includes a zero-dependency, Studio-styled login page (`/_lyn/admin/login`, `POST /_lyn/admin/api/login`, `POST /_lyn/admin/api/logout`) with brute-force rate limiting (counted in `Cache` when that is a shared store; `10` attempts / `60s` from one address, `20` / `300s` on one account from addresses that haven't signed in to it in the last 30 days), signed purpose-separated HttpOnly cookies, and a Sign Out button in the topbar.

Credentials are verified automatically in this priority order:
1. **Custom verifier**: `app.admin(authenticate=lambda email, password, req: ...)`
2. **Environment credentials**: `LYN_ADMIN_PASSWORD_HASH` (or `LYN_ADMIN_PASSWORD`) + optional `LYN_ADMIN_EMAIL` / `LYN_ADMIN_USER` (defaults to `admin`)
3. **Database `users` table (`Auth`)**: verifies email/username against `Auth.table_name()` and `Auth.password_column()` with constant-time dummy-hash protection. Without an `ability`, `guard` or `authenticate`, only administrators get in: an admin `role` (below), or the `admin` or `*` permission. Any other account gets `403`

While the `users` table decides who gets in and the database can't be reached, the console is closed for everybody, you included: pages answer `403`, the API `503`, and the terminal or the log has the error. Start the database, or set `LYN_ADMIN_PASSWORD` to get in without it.

A session lasts 24 hours and follows its login: for a database account, the row is read again on each request, so a changed role counts at once and a changed password or a deleted row ends the session. A changed `LYN_ADMIN_PASSWORD*` ends sessions made with the old one. The framework can't recheck an `authenticate=` login: call `Auth.revoke_user_sessions(user_id)` to end those.

### Localhost Quick Admin Sign-In (Development Only)

In development, while nothing else protects the console (no `LYN_ADMIN_PASSWORD` / `LYN_ADMIN_PASSWORD_HASH`, `ability`, `guard` or `authenticate`), the login screen displays a **Localhost Dev — Quick Admin Sign-In** selector listing accounts whose `role` is in `("admin", "super", "superadmin", "super_admin", "owner")` for one-click sign-in via `POST /_lyn/admin/api/dev-login`. Non-admin accounts are excluded and refused, and the endpoint is **strictly disabled in production**.

It asks for no password, so it is only for you, at this computer:

- The address in the browser has to be `localhost`, `*.localhost` or a loopback address (`127.0.0.1`, `[::1]`). A name in `LYN_ADMIN_HOSTS` or `allowed_hosts` doesn't count: whoever reaches the console by that name (a tunnel's visitor, or a website that points its own domain at your machine) would be signed in without a password.
- Visitors of a tunnel or proxy that says who it connects for (ngrok and cloudflared do) don't get it, though it connects from `127.0.0.1` too: the address it passes on isn't this computer's. The same goes for the whole console while nothing protects it. The rule is [Lyn Studio's](studio-lsp-testing.md#lyn-studio-_lynstudio).
- Its session works at this computer only, and ends once a password or another access rule is set.

To show the console to someone through a tunnel, set `LYN_ADMIN_PASSWORD`, and the tunnel's name in `LYN_ADMIN_HOSTS`: under `lynpy serve`, a password doesn't open the console at names you didn't list.

**What passes on no address opens the console to everyone it lets in**: `ssh -R`, `ngrok tcp`, or nginx with only `proxy_pass`. Lyn can't tell their visitors from you. [Lyn Studio](studio-lsp-testing.md#lyn-studio-_lynstudio) has the lines a proxy on your own computer needs.

### Production Configuration (Fail-Closed)

In production (`APP_ENV=production`), `app.admin()` refuses to start unless at least one of `ability`, `guard`, `authenticate`, or `LYN_ADMIN_PASSWORD` / `LYN_ADMIN_PASSWORD_HASH` is configured:

```python
from lyn import App, Auth

# Option 1: Gate with Auth ability (built-in login screen; pass built_in_login=False to 302 redirect)
app.admin(
    ability="admin",
    title="Acme Admin",
    allowed_hosts=["admin.acme.test"],
)

# Option 2: Custom credential verifier + custom mount prefix
app.admin(
    authenticate=lambda email, pw, req: verify_admin(email, pw),
    title="Acme Admin",
    prefix="/internal/admin",
)

# Option 3: Explicit request guard callback (must return True)
app.admin(
    guard=lambda req: Auth.can("admin"),
    allowed_hosts=["admin.acme.test"],
)
```

Security guarantees enforced on every request:
- Every `/_lyn/admin/api/*` call requires `X-Lyn-Admin: 1`, same-origin `Origin`/`Host`, and non-`cross-site` `Sec-Fetch-Site`.
- Per-item `@admin(ability="...")` (or `@auth("...")`) hides unauthorized items from `/_lyn/admin/api/schema` and refuses direct `/_lyn/admin/api/invoke` calls with HTTP `403`.
- Target functions' own `@auth`, `@permission`, and `@rate_limit` decorators are always enforced on invocation, on `Admin.register(...)` handlers too, and so is the app's `Config.rpc_guard` (except for `@route` endpoints).
- Responses always include `Cache-Control: no-store`, `X-Frame-Options: DENY`, `Content-Security-Policy: frame-ancestors 'none'`, `Cross-Origin-Resource-Policy: same-origin`, and `Referrer-Policy: same-origin`.

---

## 8. Granular RBAC — Permission Objects, Roles & User Groups

Lyn Admin includes a built-in **Access Control** tab (`/_lyn/admin#rbac/roles`) where administrators create **Roles**, assign granular **Permission Objects** via categorized checkboxes (or wildcards like `*` and `tasks.*`), create **User Groups**, assign Roles to User Groups, manage group members, and inspect any user's effective permissions live.

### Who may change roles

Getting into the console isn't enough to use Access Control, or a support account could give itself every permission:

- **Full access**: `role` is `admin`, `super`, `superadmin`, `super_admin` or `owner`; the user holds `admin` or `*`; the console itself is gated with `ability="admin"`; the console is in its localhost development mode; a `guard` let in somebody who isn't a signed-in user; or `authenticate` returned a user without a role.
- **The `admin.rbac` permission**: may see the tab and edit roles and groups, but only give, take away or edit permissions they hold themselves.

Everybody else gets a `403` on that tab. The inspector shows a user's id, name, email and role, never the row's other columns.

Looking at the tab changes nothing in your database: the tables of Access Control are made by the first role, group or permission that
is saved (or by `Permissions.ensure_tables()`). A change is saved whole or not at all, and one to a role or group that doesn't exist is
refused. So a seed makes the roles first, then gives them out:

```python
support = Permissions.create_role("Support", permissions=["tickets.*"])
Permissions.create_user_group("Desk", role_ids=[support["id"]], member_ids=[7, 12])
```

### 4 Ways Developers Define & Check Permission Objects

Permission Objects are automatically discovered across your `.lynpy` project and surfaced inside `/_lyn/admin#rbac/permissions` and the role permission matrix:

1. **JSX element or component tag (`permission="..."`)** — unauthorized elements are omitted cleanly from both SSR HTML and reactive browser renders (no `permission` attribute leaks into DOM HTML):
   ```python
   <div permission="tasks.delete" class="danger-zone">
       <button onClick={lambda: delete_task(task["id"])}>Delete</button>
   </div>
   <BillingPanel permission="billing.view" />
   ```
2. **Component, page, endpoint, or RPC decorator (`@permission(...)`)**:
   ```python
   @permission("analytics.view", label="View Sprint Analytics", group="Analytics", fallback="<p>Restricted</p>")
   def AnalyticsWidget():
       return <section>Sprint Velocity</section>
   ```
3. **Top component body (`isAllowed()` / `is_allowed()`)**:
   ```python
   can_manage_columns = isAllowed("board.manage_columns")
   if not is_allowed("tasks.view"):
       return ""
   ```
4. **Inline JSX flow (`isAllowed("key")` / `is_allowed("key")`)**:
   ```python
   {<button onClick={open_create}>New Task</button> if isAllowed("tasks.create") else None}
   {<a href="/export">Export CSV</a> if is_allowed("tasks.export") else <span>Read-only</span>}
   ```

Effective permissions for the active user are evaluated on the server during SSR and hydrated into `<meta name="lyn-permissions" content="[...]">` so reactive client-side re-renders and SPA navigations stay 100% consistent with server-side checks. Only pages whose browser code asks for a permission have it: the others don't look for the roles in the database. Programmatic definitions (`Permissions.define()`), role/group seeding (`Permissions.create_role()`, `Permissions.create_user_group()`), OR expressions (`"tasks.edit|tasks.manage"`), and wildcards (`"*"`, `"tasks.*"`, `"billing:*"`) are all supported out of the box.
