# Python Functions in the Browser (`__pe.py`)

When an interactive `.lynpy` component uses Python built-ins, comprehensions, f-strings, slicing, or string/list/dict methods, `PyToJs` compiles them to `__pe.py.*` calls and **tree-shakes `runtime/dist/py.json`** per page so only the helpers actually referenced are shipped to the browser.

## Python Semantics Preserved in JS

- **Truthiness (`__pe.py.bool`)**: `[]`, `{}`, `""`, `0`, `None`, and `False` are falsy (and `float("nan")` is truthy) — matching Python, not JavaScript!
- **Dict order**: a dict keeps its keys in the order they were added, as in Python, integer keys included. (A plain JS object lists integer-like keys first: `{"b": 1, 10: 2, 2: 3}` would loop as `2, 10, b`.) Loops, `.keys()`/`.values()`/`.items()`, `list(d)`, copies, `{**a, **b}`, `a | b`, comprehensions and `str(d)` all follow that order; a key deleted and set again goes last. State the server sends, RPC results and live events keep the order Python wrote them in, and what goes back to the server keeps it too.
- **Dict keys**: `d[True]` and `d[1.0]` are the key `1`, as in Python.
- **Deep equality (`__pe.py.eq`)**: `[1, 2] == [1, 2]` and `{"a": 1} == {"a": 1}` compare structurally.
- **Membership (`__pe.py.contains`)**: `x in s` works on strings, lists, and dict keys.
- **Negative indexing & slicing**: `items[-1]`, `items[1:4]`, `text[::-1]`.
- **f-strings & format specs**: `f"{price:.2f}"`, `f"{count:,}"`, `f"{num:02d}"`, `f"{ratio:.1%}"`.
- **Comprehensions & generator expressions**: `[x * 2 for x in nums if x > 0]`, `sum(1 for t in tasks if t["open"])`, `{k: v for k, v in pairs}`.
- **Operators**: `+` (number, string, list concat), `*` (number, string/list repeat), `//` (floor division), `%` (Python modulo and `"%s" % val`), `|` (dict merge, or bitwise or), `del d[k]` / `del xs[i]`.
- **Conversions**: `int()` and `float()` raise `ValueError` for text that isn't a number (`int("12abc")`, `float("")`), and read `"1_000"`, `"0x1A"` with base 16, `"inf"` and `"nan"`; `round()` rounds a half to even (`round(2.5)` is `2`); `str()` of a list or dict is its Python repr (`[1, 'a', None]`), and `str(1e-05)` is `1e-05`.
- **Ordering**: `sorted()`, `min()` and `max()` order lists item by item (`sorted(rows, key=lambda r: (r["p"], r["n"]))`) and raise `TypeError` for values Python can't order (`sorted([1, "a"])`).

## Supported Built-ins & Methods

| Category | Compiled Functions / Methods |
| --- | --- |
| **Built-ins** | `len`, `str`, `repr`, `int`, `float`, `bool`, `abs`, `round`, `min`, `max`, `sum`, `any`, `all`, `range`, `enumerate`, `zip`, `sorted(it, key=..., reverse=...)`, `reversed`, `list`, `tuple`, `set`, `dict`, `map`, `filter`, `format` (also passed as values: `sorted(xs, key=len)`, `map(str, xs)`) |
| **Strings** | `.upper()`, `.lower()`, `.capitalize()`, `.title()`, `.strip()`, `.lstrip()`, `.rstrip()`, `.startswith()`, `.endswith()`, `.split()`, `.splitlines()`, `.join()`, `.replace()`, `.find()`, `.count()`, `.isdigit()`, `.isalpha()`, `.isalnum()`, `.isspace()`, `.zfill()`, `.removeprefix()`, `.removesuffix()` |
| **Lists** | `.append()`, `.extend()`, `.insert()`, `.remove()`, `.pop()`, `.clear()`, `.copy()`, `.index()`, `.count()` |
| **Dicts** | `.get()`, `.keys()`, `.values()`, `.items()`, `.update()`, `.setdefault()`, `.pop()`, `.clear()`, `.copy()` |
| **Lyn Helpers** | `z_index`, `z_index_next`, `z_index_release`, `navigate`, `Page.path`, `Page.title`, `Page.head`, `Page.redirect` |

## Pure Helper Functions (`__pe.fn.*`)

Any pure lowercase Python function in a `.lynpy` file that isn't called as a server RPC (e.g., `def col_label(col: str) -> str:`) is automatically compiled to `__pe.fn.col_label` so markup can call it synchronously in both Python SSR and the browser with zero network round trips.

Only the helpers that the page's browser code calls are sent, with the ones those call in turn. A helper used only on the server stays there, and so does one with a decorator: a guard would be skipped in the browser. One that is sent can be read by every visitor, so keep keys and rules out of it.

## Where the browser differs

JavaScript can't tell some Python values apart, so a few things come out differently in the browser. `tests/test_parity.py`
runs the same fixtures as Python and, compiled, in Node, and pins each of these down (`KNOWN_DIFFERENCES`).

- **Dict keys are strings.** A JS object's keys are strings, so `1`, `1.0`, `True` and `"1"` are all the key `"1"`
  in the browser. Python's `1`, `1.0` and `True` are one key too, but `{1: "a", "1": "b"}` has two keys in Python
  and one in the browser. Reading keys back (`for k in d`, `d.keys()`, `d.items()`) gives strings: `k + 1` is
  `"11"` there, `sorted()` of int keys sorts them as text. Write `int(k)` where you need the number: it works the
  same on both sides. (JSON does the same, so this is also what the server gets back from the browser:
  `json.dumps({1: "a"})` is `{"1": "a"}`.) A `None` key is `"null"`, as `json.dumps` writes it.
- **A whole float is an int.** `2.0` and `2` are the same number in JS: `str(10 / 2)` is `"5"` in the browser and
  `"5.0"` in Python. Format numbers explicitly (`f"{x:.1f}"`) where it matters.
- **A tuple is a list.** `(1, 2) == [1, 2]` is `True` in the browser.
- **`<`, `<=`, `>`, `>=` are JavaScript's.** They compare numbers and strings as Python does, but two lists compare
  as text (`[10] < [9]` is `True`) and mixed types don't raise (`None < 1` is `True`). `sorted()`, `min()` and
  `max()` don't have this difference.
