# Built-in UI Components (`DataTable`, `Pagination`, `VirtualList`, `CrudPanel`)

lyn-python ships the same four ready-made components as Lyn PHP. Each one is a plain `.lynpy` file. You copy it into
your app, where it is yours to read and change.

| Component | Category | What it does | JavaScript |
| --- | --- | --- | --- |
| `DataTable` | Data | Live search, column sorting, row selection, per-page selector and pagination | island |
| `Pagination` | Navigation | Page links with a window of pages, `…` gaps, Prev/Next and "Showing 1–20 of 240" | none (static) |
| `VirtualList` | Data | Scrolls 10,000+ rows smoothly: only the rows in view (plus a buffer) are in the page | island |
| `CrudPanel` | CRUD | Create, edit, delete, search and page through rows, with required-field checks | island |

## Add one to your app

```bash
lynpy ui:list                 # what is available
lynpy ui:add DataTable        # writes ui/components/DataTable.lynpy
lynpy ui:add CrudPanel my-app # into another project
lynpy ui:add DataTable --force   # replace your copy with the built-in one again
```

`ui:add` writes into `components/` in your project's first source folder (`ui/components/` in a new app). It never
writes into the pages folder, where a component would become a page. Components are found by name anywhere in your
sources, so once added, any page can use the component without an import.

## DataTable

```python
def Users():
    users = Db.table("users").order_by("id").get()
    return (
        <DataTable
            rows={users}
            columns={[{"key": "id", "label": "ID"}, {"key": "name", "label": "Name"}, {"key": "email", "label": "Email"}]}
            per_page={15}
            title="Users"
            search_placeholder="Find a user..."
        />
    )
```

| Prop | Default | |
| --- | --- | --- |
| `rows` | | List of dicts. Give each one an `"id"`: selection and row keys use it |
| `columns` | | `[{"key": ..., "label": ...}]`, in display order. The table starts sorted by the first column |
| `per_page` | `15` | Rows per page; the reader can change it to 10, 15, 25 or 50 |
| `title` | `""` | Shown in the toolbar |
| `search_placeholder` | `"Search..."` | |

Search matches any column, ignoring case. Clicking a header sorts by that column, and clicking again reverses the
order. A column whose values are all numbers sorts as numbers; any other column sorts as text, ignoring case.
All of this runs in the browser on the rows the page was rendered with. To work with a table too large to send to the
browser, page on the server with `Pagination` instead.

## Pagination

```python
# ui/pages/users.lynpy: the `page` parameter makes the route /users/:page
def Users(page: int):
    per_page = 20
    total = Db.table("users").count()
    rows = Db.table("users").order_by("id").limit(per_page).offset((page - 1) * per_page).get()
    return (
        <div>
            <ul>{[<li key={u["id"]}>{u["name"]}</li> for u in rows]}</ul>
            <Pagination page={page} last_page={(total + per_page - 1) // per_page} total={total} per_page={per_page} base_url="/users/" />
        </div>
    )
```

| Prop | Default | |
| --- | --- | --- |
| `page` | | Current page, from 1; values out of range are clamped |
| `last_page` | | Number of pages |
| `total` | | Number of items, for the "Showing 21–40 of 240" line |
| `per_page` | `20` | |
| `base_url` | `"?page="` | Each link is `base_url + page number`, e.g. `"/users/"` or `"/users?page="` |

Pagination has no state or handlers, so it ships no JavaScript. The links are ordinary `<a href>`s: with SPA
navigation on, they switch pages without a full reload. The current page has `aria-current="page"`, and Prev and Next
become `aria-disabled` text on the first and last page.

## VirtualList

```python
def Logs():
    return (
        <VirtualList
            rows={load_log_lines()}
            columns={[{"key": "id", "label": "#"}, {"key": "level", "label": "Level"}, {"key": "message", "label": "Message"}]}
            row_height={40}
            height={460}
        />
    )
```

| Prop | Default | |
| --- | --- | --- |
| `rows`, `columns` | | As for `DataTable` |
| `row_height` | `40` | Pixel height of every row: the list positions rows by it |
| `height` | `460` | Pixel height of the scroll area |
| `overscan` | `6` | Extra rows rendered above and below the visible ones, so fast scrolling shows no gaps |
| `search_placeholder` | `"Filter rows..."` | |

The page holds about `height / row_height + 2 × overscan` rows at any time (25 with the defaults), whatever the
length of `rows`. Clicking a row highlights it. The rows are sent to the browser once, as part of the page.

## CrudPanel

```python
def Products():
    return (
        <CrudPanel
            title="Products"
            columns={[{"key": "name", "label": "Name", "required": True}, {"key": "price", "label": "Price"}]}
            initial_rows={[{"id": 1, "name": "Mug", "price": "12"}]}
            per_page={10}
        />
    )
```

| Prop | Default | |
| --- | --- | --- |
| `title` | | Shown in the toolbar |
| `columns` | | `[{"key", "label", "required"?}]`; a required field must not be blank when saving |
| `initial_rows` | `[]` | Starting rows. New rows get the next free `id` |
| `per_page` | `10` | |

The rows live in the browser, so changes are lost on reload. That suits prototypes and admin screens. To keep the
changes, add server functions to your copy (see [Components](components.md#direct-server-rpcs-zero-asyncawait)): for
example, in `save()`, call `rows = save_product(draft)`, where `save_product` writes to the database and returns the
fresh rows.

## Share your own components

```bash
# Package any .lynpy file (it must compile and contain a component)
lynpy ui:export ui/components/Badge.lynpy --version=1.2.0 --author="Ada" --tags=badge,status
# -> dist/ui/Badge.lyn-ui.json

# Install a bundle someone shared
lynpy ui:install Badge.lyn-ui.json
```

A `.lyn-ui.json` bundle uses Lyn PHP's `lyn-ui/v1` format plus `"language": "python"`:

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

`ui:install` checks the bundle before writing anything:
- It refuses bundles for other Lyn ports (a PHP `.lyn` or Java `.lynj` component).
- It refuses source that does not compile.
- It refuses names that are not plain identifiers.
- It refuses bundles over 2 MiB.
- It does not overwrite an existing component without `--force`.

An installed component is code that runs in your app, so install bundles only from people you trust, and read the
source first.

From Python code: `from lyn.ui import UiKit`, then `UiKit.catalog()`, `UiKit.add(name, dest_dir)`,
`UiKit.export(file, out_file, meta)` and `UiKit.install(path_or_json, dest_dir)`.
