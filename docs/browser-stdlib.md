# Python Functions in the Browser (`__pe.py`)

When an interactive `.lynpy` component uses Python built-ins, comprehensions, f-strings, slicing, or string/list/dict methods, `PyToJs` compiles them to `__pe.py.*` calls and **tree-shakes `runtime/dist/py.json`** per page so only the helpers actually referenced are shipped to the browser.

## Python Semantics Preserved in JS

- **Truthiness (`__pe.py.bool`)**: `[]`, `{}`, `""`, `0`, `None`, and `False` are falsy — matching Python, not JavaScript!
- **Deep equality (`__pe.py.eq`)**: `[1, 2] == [1, 2]` and `{"a": 1} == {"a": 1}` compare structurally.
- **Membership (`__pe.py.contains`)**: `x in s` works on strings, lists, and dict keys.
- **Negative indexing & slicing**: `items[-1]`, `items[1:4]`, `text[::-1]`.
- **f-strings & format specs**: `f"{price:.2f}"`, `f"{count:,}"`, `f"{num:02d}"`, `f"{ratio:.1%}"`.
- **Comprehensions & generator expressions**: `[x * 2 for x in nums if x > 0]`, `sum(1 for t in tasks if t["open"])`, `{k: v for k, v in pairs}`.
- **Operators**: `+` (number, string, list concat), `*` (number, string/list repeat), `//` (floor division), `%` (Python modulo and `"%s" % val`).

## Supported Built-ins & Methods

| Category | Compiled Functions / Methods |
| --- | --- |
| **Built-ins** | `len`, `str`, `int`, `float`, `bool`, `abs`, `round`, `min`, `max`, `sum`, `any`, `all`, `range`, `enumerate`, `zip`, `sorted(it, key=..., reverse=...)`, `reversed`, `list`, `tuple`, `set`, `dict`, `map`, `filter`, `format` |
| **Strings** | `.upper()`, `.lower()`, `.capitalize()`, `.title()`, `.strip()`, `.lstrip()`, `.rstrip()`, `.startswith()`, `.endswith()`, `.split()`, `.splitlines()`, `.join()`, `.replace()`, `.find()`, `.count()`, `.isdigit()`, `.isalpha()`, `.isalnum()`, `.isspace()`, `.zfill()`, `.removeprefix()`, `.removesuffix()` |
| **Lists** | `.append()`, `.extend()`, `.insert()`, `.remove()`, `.pop()`, `.clear()`, `.copy()`, `.index()`, `.count()` |
| **Dicts** | `.get()`, `.keys()`, `.values()`, `.items()`, `.update()`, `.pop()`, `.clear()`, `.copy()` |
| **Lyn Helpers** | `z_index`, `z_index_next`, `z_index_release`, `navigate`, `Page.path`, `Page.title`, `Page.head`, `Page.redirect` |

## Pure Helper Functions (`__pe.fn.*`)

Any pure lowercase Python function in a `.lynpy` file that isn't called as a server RPC (e.g., `def col_label(col: str) -> str:`) is automatically compiled to `__pe.fn.col_label` so markup can call it synchronously in both Python SSR and the browser with zero network round trips.
