# Built-in & Shareable UI Components

lyn-python comes with four ready-made components: the same ones Lyn PHP has. You copy one into your app with a
single command (or a click in Lyn Studio), then use it in any page like an HTML tag.

| Component | What it gives you | When to reach for it |
| --- | --- | --- |
| `DataTable` | Search box, sortable columns, row checkboxes, page size picker, Prev/Next | Admin lists and reports up to a few thousand rows |
| `Pagination` | "Showing 21–40 of 235", page links with `…` gaps, Prev/Next | Data you load one page at a time on the server |
| `VirtualList` | A list that stays fast with 10,000+ rows, with a filter box | Logs, events, long exports |
| `CrudPanel` | A table with + New, Edit and Delete, a form with required fields, search and paging | Prototypes and admin screens |

Each one has full docs, with many use cases, in the
[python-components repository](https://github.com/lynjsx/python-components):
[DataTable](https://github.com/lynjsx/python-components/blob/main/components/Data/DataTable/docs/README.md),
[Pagination](https://github.com/lynjsx/python-components/blob/main/components/Navigation/Pagination/docs/README.md),
[VirtualList](https://github.com/lynjsx/python-components/blob/main/components/Data/VirtualList/docs/README.md),
[CrudPanel](https://github.com/lynjsx/python-components/blob/main/components/CRUD/CrudPanel/docs/README.md).

On this page:
1. [Add a component to your app](#1-add-a-component-to-your-app)
2. [Quick examples of all four](#2-quick-examples-of-all-four)
3. [Recipes](#3-recipes)
4. [The UI Kit tab in Lyn Studio](#4-the-ui-kit-tab-in-lyn-studio)
5. [Installing from GitHub, and the lock file](#5-installing-from-github-and-the-lock-file)
6. [Sharing your own components](#6-sharing-your-own-components)
7. [Using the kit from Python](#7-using-the-kit-from-python)
8. [Troubleshooting](#8-troubleshooting)

---

## 1. Add a component to your app

From your app's folder (the one with `lyn.json`):

```bash
lynpy ui:list                    # see what's available
lynpy ui:add DataTable           # writes ui/components/DataTable.lynpy
```

What just happened:
- `ui:add` **copied** the component's source file into your app. It is now your file: open it, read it, change it.
  Updating lyn-python never touches it.
- It went into `components/` in your first source folder (`ui/components/` in an app made with `lynpy new`). It
  is never put in `ui/pages/`, where it would become a page.
- **You don't need to import it.** lyn-python finds components by name in all your source folders, so any page
  can now write `<DataTable ... />`.

More options:

```bash
lynpy ui:add CrudPanel path/to/other-app   # add to another app
lynpy ui:add DataTable --force             # replace your copy with the original (your changes are lost)
lynpy ui:list --json                       # machine-readable list
```

> **Tip:** commit your app to git before `--force`, so you can get your changes back.

## 2. Quick examples of all four

Each of these is a complete page. Save it under `ui/pages/`, run `lynpy serve`, and open the URL in the comment.

### DataTable

```python
# ui/pages/products.lynpy  ->  http://127.0.0.1:8080/products
def Products():
    columns = [
        {"key": "name", "label": "Product"},   # "key" = which dict key, "label" = header text
        {"key": "price", "label": "Price"},
    ]
    rows = [
        {"id": 1, "name": "Mug", "price": 12},  # every row needs a unique "id"
        {"id": 2, "name": "Lamp", "price": 40},
        {"id": 3, "name": "Desk", "price": 250},
    ]
    return <DataTable rows={rows} columns={columns} title="Products" per_page={10} />
```

Try it: type in the search box, click "Price" twice, tick two rows.

### Pagination

A page parameter becomes part of the URL: `def Items(page: int)` in `items.lynpy` is the page `/items/:page`.

```python
# ui/pages/items.lynpy  ->  http://127.0.0.1:8080/items/1
ALL_ITEMS = [{"id": i, "name": f"Item {i}"} for i in range(1, 236)]
PER_PAGE = 20


def Items(page: int):
    page = int(page) if str(page).isdigit() else 1          # /items/abc -> page 1
    last_page = (len(ALL_ITEMS) + PER_PAGE - 1) // PER_PAGE  # divide, rounding up: 235 / 20 -> 12
    start = (page - 1) * PER_PAGE
    shown = ALL_ITEMS[start:start + PER_PAGE]
    return (
        <main>
            <ul>{[<li key={item["id"]}>{item["name"]}</li> for item in shown]}</ul>
            <Pagination page={page} last_page={last_page} total={len(ALL_ITEMS)} per_page={PER_PAGE} base_url="/items/" />
        </main>
    )
```

Pagination is plain links: it ships **no JavaScript**, and every page has its own URL.

### VirtualList

```python
# ui/pages/log.lynpy  ->  http://127.0.0.1:8080/log
def Log():
    rows = [{"id": i, "message": f"Event number {i}"} for i in range(10000)]
    columns = [{"key": "id", "label": "#"}, {"key": "message", "label": "Message"}]
    return <VirtualList rows={rows} columns={columns} row_height={40} height={460} />
```

Scroll: 10,000 rows, but only about 25 are ever in the page. Every row must be exactly `row_height` pixels tall.

### CrudPanel

```python
# ui/pages/team.lynpy  ->  http://127.0.0.1:8080/team
def Team():
    columns = [
        {"key": "name", "label": "Name", "required": True},   # can't be saved empty
        {"key": "role", "label": "Role"},
    ]
    people = [{"id": 1, "name": "Elena", "role": "Chair"}, {"id": 2, "name": "Marco", "role": "Treasurer"}]
    return <CrudPanel title="Team" columns={columns} initial_rows={people} per_page={10} />
```

Out of the box, changes live in the browser and are gone after a reload. Recipe 3.4 shows how to save them.

### All props at a glance

| Component | Props (defaults) |
| --- | --- |
| `DataTable` | `rows`, `columns`, `per_page=15`, `title=""`, `search_placeholder="Search..."` |
| `Pagination` | `page`, `last_page`, `total`, `per_page=20`, `base_url="?page="` (set it to your route, like `"/items/"`) |
| `VirtualList` | `rows`, `columns`, `row_height=40`, `height=460`, `overscan=6`, `search_placeholder="Filter rows..."` |
| `CrudPanel` | `title`, `columns` (with optional `"required": True`), `initial_rows=[]`, `per_page=10` |

`rows` is always a list of dicts, each with a unique `"id"`. `columns` is always a list of
`{"key": ..., "label": ...}` dicts, in the order to show them.

---

## 3. Recipes

### 3.1 A table from your database

`Db` is available in every `.lynpy` file (set up the connection once in `app/bootstrap.py`, see
[Database](database.md)):

```python
def Customers():
    rows = Db.table("customers").select("id", "name", "email", "city").order_by("name").get()
    columns = [
        {"key": "name", "label": "Name"},
        {"key": "email", "label": "Email"},
        {"key": "city", "label": "City"},
    ]
    return <DataTable rows={rows} columns={columns} title="Customers" per_page={25} />
```

`.select(...)` matters: every key in `rows` is sent to the browser, so leave out what you don't show,
especially private fields like password hashes.

### 3.2 Server-side pages for a big table

When a table is too big to send at once, read one page with `limit`/`offset` and add `Pagination`:

```python
# ui/pages/orders.lynpy  ->  /orders/1, /orders/2, ...
PER_PAGE = 50


def Orders(page: int):
    page = int(page) if str(page).isdigit() and int(page) > 0 else 1
    total = Db.table("orders").count()
    last_page = max(1, (total + PER_PAGE - 1) // PER_PAGE)
    page = min(page, last_page)
    rows = Db.table("orders").order_by("id", "desc").limit(PER_PAGE).offset((page - 1) * PER_PAGE).get()
    columns = [{"key": "id", "label": "Order"}, {"key": "status", "label": "Status"}, {"key": "total", "label": "Total"}]
    return (
        <main>
            <DataTable rows={rows} columns={columns} per_page={PER_PAGE} title={f"Orders, page {page}"} />
            <Pagination page={page} last_page={last_page} total={total} per_page={PER_PAGE} base_url="/orders/" />
        </main>
    )
```

DataTable searches and sorts **within** the current page; Pagination moves between pages.

To make `/orders` (without a number) work too, add `ui/pages/orders/index.lynpy`:

```python
def Index():
    Page.redirect("/orders/1")
    return <p>Redirecting…</p>
```

### 3.3 Nicer values in a table

Tables show values as text. Format them in Python before passing them in:

```python
def money(amount) -> str:
    return f"${amount:,.2f}"            # 1234.5 -> "$1,234.50"


def Invoices():
    invoices = Db.table("invoices").select("id", "number", "amount", "paid").get()
    rows = [
        {"id": i["id"], "number": i["number"], "amount": money(i["amount"]), "paid": "Yes" if i["paid"] else "No"}
        for i in invoices
    ]
    columns = [{"key": "number", "label": "Invoice"}, {"key": "amount", "label": "Amount"}, {"key": "paid", "label": "Paid"}]
    return <DataTable rows={rows} columns={columns} title="Invoices" />
```

A column sorts as numbers only when every value is a number. `"$1,234.50"` is text, so it sorts as text.

### 3.4 Saving CrudPanel changes to the database

Make a copy of CrudPanel for one table, and give it server functions. Lowercase functions in the same `.lynpy` file
that a button calls run **on the server**, without any fetch code.

1. `cp ui/components/CrudPanel.lynpy ui/components/ProductPanel.lynpy`, and rename `def CrudPanel(` to
   `def ProductPanel(` in the new file.
2. Add these functions to `ProductPanel.lynpy`, above the component:

```python
def list_products():
    return Db.table("products").select("id", "name", "price").order_by("id").get()


@auth("admin")                       # only admins may change products
def save_product(row: dict):
    clean = validate(                # check the input on the server, too
        {"name": str(row.get("name", "")).strip(), "price": str(row.get("price", "")).strip()},
        {"name": "required|max:120", "price": "required"},
    )
    row_id = int(row.get("id") or 0)
    if row_id > 0:
        Db.table("products").where("id", row_id).update(clean)
    else:
        Db.table("products").insert(clean)
    return list_products()           # the panel shows exactly what is saved


@auth("admin")
def delete_product(row_id: int):
    Db.table("products").where("id", int(row_id)).delete()
    return list_products()
```

3. In `ProductPanel.lynpy`, change `save()` and `remove()` to call them:

```python
    def save():
        for col in columns:
            if col.get("required") and str(draft.get(col["key"], "")).strip() == "":
                error = f"{col['label']} is required."
                return
        try:
            rows = save_product({**draft, "id": editing_id})
        except Exception as ex:
            error = ex.message       # e.g. "name must be at most 120 characters"
            return
        show_form = False
        error = ""

    def remove(row_id):
        rows = delete_product(row_id)
```

4. Use it in a page:

```python
def Products():
    columns = [{"key": "name", "label": "Name", "required": True}, {"key": "price", "label": "Price", "required": True}]
    rows = Db.table("products").select("id", "name", "price").order_by("id").get()
    return <ProductPanel title="Products" columns={columns} initial_rows={rows} />
```

The [CrudPanel docs](https://github.com/lynjsx/python-components/blob/main/components/CRUD/CrudPanel/docs/README.md#5-saving-changes-to-the-database)
explain each step in more detail.

### 3.5 Doing something with DataTable's selected rows

In your copy of `DataTable.lynpy`, `selected` is the list of ticked row ids. Add a server function and a button:

```python
def archive_rows(ids: list):
    Db.table("tickets").where("id", "in", [int(i) for i in ids]).update({"archived": 1})
    return []                         # becomes the new selection: nothing ticked


# inside DataTable's toolbar, next to the "N selected" badge:
<button onClick={lambda: (selected := archive_rows(selected))}>Archive selected</button>
```

Protect it with `@auth(...)` if not everyone who can see the page may archive.

### 3.6 Two components on one page

Each component keeps its own state:

```python
def Dashboard():
    return (
        <main style="display:grid;gap:24px">
            <DataTable title="Open tickets" rows={open_tickets()} columns={TICKET_COLUMNS} per_page={10} />
            <VirtualList rows={recent_events()} columns={EVENT_COLUMNS} height={320} />
        </main>
    )
```

---

## 4. The UI Kit tab in Lyn Studio

Lyn Studio is the developer dashboard at `http://127.0.0.1:8080/_lyn/studio`, available while `lynpy serve` runs on
your machine. Its **UI Kit** tab has:

| Sidebar entry | What you can do |
| --- | --- |
| **Built-in UI Kit** | See the four components and **+ Add to Project** (same as `lynpy ui:add`) |
| **Online Explorer** | Browse components on GitHub (by default [lynjsx/python-components](https://github.com/lynjsx/python-components)), filter by category and tag, read Source, Docs and FAQ, run the **Demo**, and **+ Install** |
| **CRUD Generator** | A page that edits a table (same as `lynpy make:crud`) |
| **Export Bundle** | Turn one of your `.lynpy` files into a `.lyn-ui.json` bundle to share: copy it or download it |
| **Install Bundle** | Paste a bundle someone shared with you, and install it |

### How demos are shown safely

A demo runs the component's Python code on your machine, so Studio is careful about it:
- Demos only render after a request that Studio's own page makes (other websites can't trigger one).
- It runs when you click **Demo**. Read the **Source** first, and only run demos from people you trust.
- It runs in a process of its own: without your app's environment variables (its `.env` is in there), in a temporary
  folder, for at most 10 seconds, and it can't use the network, start programs, write files or read yours. On macOS the
  system sees to that, on Linux the kernel does (an old one doesn't for reading), and on Windows only Python itself, which
  code written for it can get around. See
  [what a demo can do on your machine](studio-lsp-testing.md#what-a-demo-can-do-on-your-machine).
- The demo opens in a sandboxed frame: its JavaScript runs, but cannot reach Studio or your app's server
  functions. (So demos that call server functions won't work in Studio; that's expected.)

---

## 5. Installing from GitHub, and the lock file

**Online Explorer** reads a GitHub repository laid out like this:

```text
registry.json
components/<Category>/<Name>/component/<Name>.lynpy
components/<Category>/<Name>/demo/Demo.lynpy
components/<Category>/<Name>/docs/README.md
components/<Category>/<Name>/faq/FAQ.md
components/<Category>/<Name>/preview/preview.svg
```

Type another `owner/repo` and branch in the boxes to browse a fork or your team's own library (it must be public).
Without a `registry.json`, Studio finds components from the folder names.

**Pinned to a commit.** A branch keeps moving, so Studio reads everything for one listing from the same commit, and
installs that commit: what you reviewed is what you get. Listings are cached for 5 minutes; **Refresh** reloads.

Redirects are followed only within the same host, and a component is never written through a symlink.

**The lock file.** Each install from GitHub is recorded in `lyn-ui.lock.json` at your app's root:

```json
{
    "lockfileVersion": 1,
    "components": {
        "ui/components/DataTable.lynpy": {
            "repo": "lynjsx/python-components",
            "branch": "main",
            "commit": "3f1c…",
            "file": "components/Data/DataTable/component/DataTable.lynpy",
            "sourceSha256": "…",
            "sha256": "…",
            "installedAt": "2026-12-16T10:30:00Z"
        }
    }
}
```

Commit this file with your app. It tells your team exactly which version of each component is installed. If the
same file is installed again from the same commit and the download doesn't match `sourceSha256`, Studio refuses to
install it, because the content of a commit never changes. `RemoteRegistry.verify_lock("lyn-ui.lock.json")` lists the
installed files that are missing or were edited since. Editing your copy is fine; the list just reminds you that it
differs.

---

## 6. Sharing your own components

### As a bundle file

```bash
# Package any .lynpy file (it must compile and contain a component)
lynpy ui:export ui/components/Badge.lynpy --version=1.2.0 --author="Ada" --tags=badge,status
# -> dist/ui/Badge.lyn-ui.json

# Someone else installs it
lynpy ui:install Badge.lyn-ui.json
```

A bundle is one JSON file with the source and some facts about it. It uses Lyn PHP's `lyn-ui/v1` format, plus
`"language": "python"`:

```json
{
    "schema": "lyn-ui/v1",
    "language": "python",
    "name": "Badge",
    "version": "1.2.0",
    "description": "Shareable Lyn UI component (Badge)",
    "author": "Ada",
    "license": "MIT",
    "tags": ["badge", "status"],
    "components": ["Badge"],
    "source": "def Badge(label: str):\n    return <span class=\"badge\">{label}</span>\n"
}
```

A component that renders others of your project names them under `"requires": ["Avatar"]` when you export it in
Studio. A bundle holds one file: export those too, and install them first. Studio's **Install Bundle** refuses a
bundle whose required components your project doesn't have, and names them.

Before writing anything, `ui:install` checks that:
- the bundle is for lyn-python (bundles for Lyn PHP's `.lyn` or Java's `.lynj` are refused);
- the source compiles and contains a component;
- the name is a plain identifier (no paths);
- it is under 2 MiB;
- it won't overwrite an existing component, unless you pass `--force`.

**An installed component is code that runs in your app.** Install bundles only from people you trust, and read
the source first.

### In the community library

To publish to [lynjsx/python-components](https://github.com/lynjsx/python-components), so everyone sees it in the
Online Explorer, follow its [CONTRIBUTING guide](https://github.com/lynjsx/python-components/blob/main/CONTRIBUTING.md).
It walks you through the folder layout, writing a demo and docs, and testing from your fork in Studio.

---

## 7. Using the kit from Python

For scripts, tests or your own tooling:

```python
from lyn.ui import UiKit, RemoteRegistry

UiKit.catalog()                                   # {"DataTable": {...}, ...}
UiKit.add("DataTable", "ui/components")          # copy a built-in; returns the new file's path
UiKit.export("ui/components/Badge.lynpy", "dist/Badge.lyn-ui.json", {"version": "1.2.0"})
UiKit.install("dist/Badge.lyn-ui.json", "ui/components", overwrite=True)

listing = RemoteRegistry.list("lynjsx/python-components", "main")
print(listing["commit"], [c["name"] for c in listing["items"]])
RemoteRegistry.install(listing["items"][0]["file"], "ui/components", commit=listing["commit"])
RemoteRegistry.verify_lock("lyn-ui.lock.json")    # {} when every installed file is unchanged
```

All of them raise `lyn.ui.UiError` with a readable message when something is wrong.

---

## 8. Troubleshooting

**`Unknown UI component 'Datatable'`**
Names are matched without regard to case, so check the spelling: `lynpy ui:list` shows them.

**`Component already exists ... (pass --force to overwrite)`**
You already have that file. Keep yours, or replace it with `--force` (your changes are lost).

**`No source folder outside the pages folder`**
Your `lyn.json` lists only the pages folder in `"sources"`. Add a parent folder, for example
`"sources": ["ui"]` with `"pages": "ui/pages"`.

**The table shows nothing**
`rows` must be a list of **dicts**, and each column's `"key"` must match the dict keys exactly (case matters).

**The page says "Not Found" for `/items`**
`def Items(page: int)` lives at `/items/:page`. Visit `/items/1`, or add the redirect from recipe 3.2.

**Online Explorer: `Could not resolve owner/repo@main to a commit (HTTP 403)`**
GitHub limits unauthenticated requests to 60 an hour per IP address. Wait a while, then click **Refresh**.

**Online Explorer: "No components published in owner/repo yet"**
The repository is empty, private, or doesn't follow the layout in section 5.
