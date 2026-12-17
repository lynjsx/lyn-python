# Shared Context, Reactive `Page` & `z_index`

## Cross-Island Shared Context (`context()`)

Share reactive state across sibling islands (such as a navbar cart badge and a product list) that persists across SPA navigations:

```python
# In Navbar.lynpy
def CartBadge():
    cart = context("cart", [])
    return <span class="badge">{len(cart)}</span>

# In ProductCard.lynpy
def AddButton(sku: str):
    cart = context("cart", [])
    return <button onClick={lambda: (cart := cart + [sku])}>Add</button>
```

On the server, `ContextStore.write("cart", initial_cart)` pre-populates context values for SSR; `ContextStore.define_policy("secret", server_only=True)` restricts exposure.

## Reactive `Page.*` Helpers

Set document metadata during SSR **and** automatically update the browser when reactive state changes:

```python
def Inbox():
    unread = state(3)
    Page.title(f"Inbox ({unread})")
    Page.meta("description", "Team messages")
    Page.head('<link rel="icon" href="/favicon.svg">')

    return (
        <div>
            <p>Path: {Page.path()}</p>
            <button onClick={lambda: (unread := max(0, unread - 1))}>Read one</button>
        </div>
    )
```

- `Page.title(text)` — sets `<title>` during SSR and updates `document.title` reactively.
- `Page.head(html)` — adds `<head>` tags, as text or as markup (`Page.head(<meta name="robots" content={robots} />)`), without duplicates, and updates them reactively.
- `Page.meta(name, content)` — adds a `<meta>` tag during SSR. The browser doesn't update it: use `Page.head()` for one that depends on state.
- Inside an `if`, `Page.title()`, `Page.head()` and `Page.redirect()` apply while that branch does: see [Conditions](components.md#conditions-if).
- `Page.path()` — returns current pathname in SSR and subscribes to `lyn:navigated` in the browser.
- `Page.redirect(url, status=302)` — sends an HTTP redirect on SSR or navigates on reactive state change. On the
  server, a URL with another host or a scheme (`https://...`, `//host`, `/\host`) raises unless you pass
  `allow_external=True` (the same goes for `Response.redirect`), so a `?next=` from a link can't send users away.
- `Page.status(code)` — sets the HTTP response status code.

## Semantic Z-Index Manager (`z_index`)

Avoid hardcoded `z-index: 99999` collisions with SSR + browser parity:

| Layer | Base Value |
| --- | --- |
| `"base"` | `0` |
| `"dropdown"` | `1000` |
| `"sticky"` | `1100` |
| `"overlay"` | `1200` |
| `"modal"` | `1300` |
| `"popover"` | `1400` |
| `"toast"` | `1500` |
| `"tooltip"` | `1600` |

```python
z = z_index("modal")          # 1300
top = z_index_next("modal")   # 1301 (monotonically stacked)
z_index_release("modal", top)
```
