# Python Functions in the Browser (`__pe.py`)

When an interactive `.lynpy` component uses Python built-ins, comprehensions, f-strings, slicing, or string/list/dict methods, `PyToJs` compiles them to `__pe.py.*` calls and **tree-shakes `runtime/dist/py.json`** per page so only the helpers actually referenced are shipped to the browser.

## Python Semantics Preserved in JS

- **Truthiness (`__pe.py.bool`)**: `[]`, `{}`, `""`, `0`, `None`, and `False` are falsy (and `float("nan")` is truthy) — matching Python, not JavaScript!
- **Dict order**: a dict keeps its keys in the order they were added, as in Python, integer keys included. (A plain JS object lists integer-like keys first: `{"b": 1, 10: 2, 2: 3}` would loop as `2, 10, b`.) Loops, `.keys()`/`.values()`/`.items()`, `list(d)`, copies, `{**a, **b}`, `a | b`, comprehensions and `str(d)` all follow that order; a key deleted and set again goes last. State the server sends, RPC results and live events keep the order Python wrote them in, and what goes back to the server keeps it too.
- **Dict keys**: `d[True]` and `d[1.0]` are the key `1`, as in Python.
- **Deep equality (`__pe.py.eq`)**: `[1, 2] == [1, 2]` and `{"a": 1} == {"a": 1}` compare structurally.
- **Membership (`__pe.py.contains`)**: `x in s` works on strings, lists, and dict keys.
- **Negative indexing & slicing**: `items[-1]`, `items[1:4]`, `text[::-1]`.
- **Strings are code points**, as in Python, not UTF-16 units: `len("😀")` is `1`, and indexing, slicing, `find()`,
  `index()`, `count()`, `zfill()` and `[::-1]` count an emoji as one character. `sorted()`, `min()` and `max()`
  order strings by code point (`"😀"` sorts after `"\uffff"`).
- **Numbers display as Python writes them.** `str()`, f-strings, `repr()` and the text the browser puts in the page
  follow Python's `str()` of a float: `0.1 + 0.2` is `0.30000000000000004`, `1e-07` stays `1e-07`, `-0.0`, `inf`,
  `-inf` and `nan`. The text the server rendered stays the same when the page hydrates, a whole float and an int
  past 2^53 too (see below).
- **f-strings, `format()` and format specs**: the whole format-spec mini-language for ints, floats and strings: fill
  and align (`<`, `>`, `^`, `=`), sign (`+`, `-`, space), `#`, `0`, width, `,` and `_` grouping, precision, and the
  types `b c d e E f F g G n o s x X %` (`n` without a locale, as `d` or `g`). Rounding is exact and half to even
  (`f"{0.125:.2f}"` is `0.12`, `f"{2.5:.0f}"` is `2`). A spec that doesn't fit the value raises Python's error
  (`f"{1.5:d}"`, `format("x", "d")`, `f"{1:.2d}"`: `ValueError`; a spec on `None` or a list: `TypeError`).
- **`%`-formatting**: `"%5.1f|%-5d" % (x, n)`, `"%(name)s" % d`, flags `#0- +`, width and precision (`*` too), and
  `d i u o x X e E f F g G c r s a %`. Too few or too many arguments raise `TypeError`, as in Python.
- **`repr()`** quotes and escapes as Python does (`repr("a\x00\u200b")` is `'a\x00\u200b'`, emoji are printed as
  they are).
- **Comprehensions & generator expressions**: `[x * 2 for x in nums if x > 0]`, `sum(1 for t in tasks if t["open"])`, `{k: v for k, v in pairs}`.
- **Operators**: `+` (number, string, list concat), `*` (number, string/list repeat), `//` (floor division), `%` (Python modulo and `"%s" % val`), `|` (dict merge, or bitwise or), `del d[k]` / `del xs[i]`.
- **Conversions**: `int()` and `float()` raise `ValueError` for text that isn't a number (`int("12abc")`, `float("")`), and read `"1_000"`, `"0x1A"` with base 16 (or base 0), `"inf"`, `"nan"`, digits of other scripts (`int("١٢")` is `12`) and Python's whitespace around the number; `int(float("inf"))` is an `OverflowError`. `round()` is exact and rounds a half to even (`round(2.5)` is `2`, `round(2.675, 2)` is `2.67`); `str()` of a list or dict is its Python repr (`[1, 'a', None]`).
- **String methods** follow Python's rules: `split()`, `strip()` and `isspace()` use Python's whitespace (`\x1c`,
  `\x85`, `\u3000`...); `splitlines()` splits at every line boundary Python knows; `title()` and `capitalize()`
  handle `ß`, `ǆ` and apostrophes as Python does; `isdigit()`, `isalpha()` and `isalnum()` are Python's Unicode
  classes (`"²".isdigit()` is `True`); `replace("", "-")` puts `-` between code points.
- **`sum()`** adds ints exactly and floats as CPython 3.12+ does, with compensated summation: `sum([0.1] * 10)` is
  `1.0`. A server on Python 3.10 or 3.11 adds floats without it, so there the last digit can differ from the
  browser.
- **Ordering**: `<`, `<=`, `>`, `>=`, `sorted()`, `min()` and `max()` order lists item by item (`[10] < [9]` is
  `False`, `sorted(rows, key=lambda r: (r["p"], r["n"]))`), strings by code point, and raise `TypeError` for values
  Python can't order (`None < 1`, `sorted([1, "a"])`).
- **Division**: `/`, `//` and `%` (and `/=`, `//=`, `%=`) raise `ZeroDivisionError` for a zero divisor, as in
  Python: `1 / 0` isn't `Infinity`. `-7 // 2` is `-4` and `-7 % 3` is `2`.

## Statements in browser code

Handlers, helpers and their nested `def`s compile these statements, with Python's meaning:

- **Assignment**: `a = b = []` (one list, two names), `x += 1` and the other augmented forms, unpacking
  (`a, (b, c) = 1, [2, 3]`, `first, *rest = items`; a count that doesn't fit raises `ValueError`), swaps
  (`a, b = b, a`, `xs[i], xs[j] = xs[j], xs[i]`), annotated locals (`total: int = 0`), `del d[k]`.
- **Scoping is Python's**: a name assigned anywhere in a function is a local of the whole function, so
  `if c: label = "a" else: label = "b"` then `return label` works, and a loop variable keeps its last value after
  the loop.
- **Control flow**: `if`/`elif`/`else`, `for` (with unpacking: `for i, (k, v) in enumerate(d.items(), start=1)`),
  `while`, `break`, `continue`, `return`, `pass`, `assert cond, "message"` (`AssertionError`).
- **Exceptions**: `try` with several `except` clauses, each tried in order (`except (KeyError, IndexError) as
  ex:`, `except LookupError:` catches both, `except Exception:` and bare `except:` catch everything), `else`,
  `finally`, `raise ValueError("bad")`, `raise` alone to re-raise. `str(ex)` is Python's message and
  `type(ex).__name__` its class. Only Python's builtin exception classes are known in the browser
  (`ValueError`, `TypeError`, `KeyError`, `IndexError`, `LookupError`, `ZeroDivisionError`, `ArithmeticError`,
  `AssertionError`, `RuntimeError`, ...); raising or catching another class, `RpcError` included, is a compile
  error.
- **Nested functions**: `def` and `lambda` inside a function, with defaults, `*args` and keyword arguments
  (`inner(1, b=2)`).
- **Names**: any Python name works, including JavaScript's reserved words (`new`, `default`, `this`, `class`
  ...) and the short names the compiled code uses (`s`, `p`, `e`, `el`): the compiler renames them in the JS.

Not compiled (a compile error): `with`, `for`/`while` with an `else:`, `yield`, `global`, `async`/`await`, classes,
`import`, `@`, bytes literals, and the methods the table below doesn't list (`set.add()`, `str.encode()`, ...).

### Browser code never ships half-compiled

Anything the browser can't run is a **compile error** with its file and line, from `lynpy check`, `lynpy compile`
and `lynpy serve`, instead of JavaScript that breaks in the page:

```
ui/pages/board.lynpy:12:1: browser code uses run_all(), which can't run in the browser: line 6: run_case() runs on
the server (a handler calls it, so it is an RPC): browser code that re-renders markup can't wait for it. Call it in a
handler and keep the result in state()
```

The usual fixes: compute the value in a handler and keep it in `state()`; move the code into the component as a
nested `def` (see [components.md](components.md#sharing-code-between-handlers)); or keep it server-only by not
using it in markup that changes.

## Errors

The helpers raise the error Python would, with its class name as the JavaScript error's `name` (`err.name` is
`"KeyError"`) and Python's message:

| Error | Raised by |
| --- | --- |
| `KeyError` | `d["missing"]`, `{}.pop("k")`, `del d["missing"]` |
| `IndexError` | `xs[5]` and `"abc"[9]` out of range, `[].pop()` |
| `ValueError` | `int("x")`, `float("")`, `xs.index(v)` / `s.index(sub)` / `xs.remove(v)` when it isn't there, `range(1, 5, 0)`, a slice step of `0`, `s.split("")`, `min([])` / `max([])`, a format spec that doesn't fit the value |
| `TypeError` | `None < 1`, `[1] < "a"`, `"a" + 1`, `None + 1`, `[1] + "a"`, `"x" * "y"`, `len(5)`, `None[0]`, `", ".join([1, 2])`, `1 in "abc"`, `sorted([1, "a"])`, `xs.extend(None)`, `{**None}`, a `%`-format with too few or too many arguments |
| `AttributeError` | a method the value doesn't have: `{"a": 1}.append(3)`, `None.append(3)`, `None.get("k")`, `[1].items()` |
| `ZeroDivisionError` | `x / 0`, `x // 0`, `x % 0` (and `/=`, `//=`, `%=`) |
| `AssertionError` | `assert` with a false condition |
| `OverflowError` | `int(float("inf"))`, `round(float("inf"))` |

`raise ValueError("bad")` raises the same error, and `except` clauses tell them apart by class as Python does.

Messages are those of a current CPython; older Python versions word some of them differently (`7 // 0` was
`integer division or modulo by zero`). Compare the class, not the message, where it matters.

An island whose code raises while the page hydrates or updates is reported with its component's name (a `lyn:error`
event on `window`), keeps what it showed, and the other islands on the page still hydrate and update (see
[Components](components.md#event-handlers-two-pythonic-styles)).

## Supported Built-ins & Methods

| Category | Compiled Functions / Methods |
| --- | --- |
| **Built-ins** | `len`, `str`, `repr`, `ascii`, `int(x, base=10)`, `float`, `bool`, `abs`, `round(x, ndigits=None)`, `min`/`max` (several values or one iterable, `key=`, `default=`), `sum(it, start=0)`, `any`, `all`, `range`, `enumerate(it, start=0)`, `zip`, `sorted(it, key=..., reverse=...)`, `reversed`, `list`, `tuple`, `set`, `dict` (also `dict(a=1)`), `map`, `filter`, `format`, `isinstance(v, T)` (`int`, `float`, `str`, `bool`, `list`, `tuple`, `dict`, `type(None)`, the exception classes, or a tuple of these), `chr`, `ord`, `hex`, `oct`, `bin`, `print` (to the console), `type(v).__name__` (also passed as values: `sorted(xs, key=len)`, `map(str, xs)`) |
| **Strings** | `.upper()`, `.lower()`, `.casefold()`, `.swapcase()`, `.capitalize()`, `.title()`, `.strip()`, `.lstrip()`, `.rstrip()`, `.startswith()`, `.endswith()`, `.split(sep, maxsplit)`, `.rsplit()`, `.splitlines(keepends)`, `.partition()`, `.rpartition()`, `.join()`, `.replace()`, `.find()`, `.rfind()`, `.index()`, `.rindex()` (with start and end), `.count()`, `.format(*args, **kwargs)`, `.isdigit()`, `.isdecimal()`, `.isnumeric()`, `.isalpha()`, `.isalnum()`, `.isspace()`, `.isupper()`, `.islower()`, `.ljust()`, `.rjust()`, `.center()`, `.zfill()`, `.removeprefix()`, `.removesuffix()` |
| **Lists** | `.append()`, `.extend()`, `.insert()`, `.remove()`, `.pop()`, `.clear()`, `.copy()`, `.index()`, `.count()`, `.sort(key=..., reverse=...)`, `.reverse()` |
| **Dicts** | `.get()`, `.keys()`, `.values()`, `.items()`, `.update()`, `.setdefault()`, `.pop()`, `.clear()`, `.copy()` |
| **Sets** | `set(xs)` is a list without duplicates in the browser: `in`, `len()`, loops and `sorted()` work; set methods (`.add()`, `.union()`, ...) are a compile error. Use a dict (`seen[k] = True`) or a list instead |
| **Lyn Helpers** | `z_index`, `z_index_next`, `z_index_release`, `navigate`, `Page.path`, `Page.title`, `Page.head`, `Page.redirect` |

## Pure Helper Functions (`__pe.fn.*`)

A lowercase function of the file that no handler calls (e.g., `def col_label(col: str) -> str:`) is compiled to
`__pe.fn.col_label` when markup that changes in the browser calls it, so it runs there synchronously with no network
round trip. (A function a handler calls is a server RPC instead: see
[components.md](components.md#direct-server-rpcs-zero-asyncawait).) The statements above work in it.

Only the helpers that the page's browser code calls are sent, with the ones those call in turn. A helper used only on the server stays there, and so does one with a decorator (other than `@cache`): a guard would be skipped in the browser, so browser code that calls it is a compile error (`price() runs only on the server: it has a decorator, which the browser can't apply`). A component with one renders nothing when browser code re-renders it. One that is sent can be read by every visitor, so keep keys and rules out of it.

Module-level constants work the same way: `STATUSES = ["todo", "done"]`, or `LABELS = [label(s) for s in
STATUSES]`, is sent when browser code reads it. A name the file imports (`import os`), assigns more than once or
defines as a class is server-only; browser code that uses it, or a helper that needs one, is a compile error naming
it. A function from another `.lynpy` file isn't available in the browser either: call it from a function of this file
that runs on the server.

Module-level code runs in the order of the file, as in Python: `DATA = make()` below `def make()` works, and an
error while a file loads is a compile error at the line of the statement that raised.

## Where the browser differs

JavaScript can't tell some Python values apart, so a few things come out differently in the browser. `tests/test_parity.py`
runs the same fixtures as Python and, compiled, in Node, and pins each of these down (`KNOWN_DIFFERENCES`).

- **Dict keys are strings.** A JS object's keys are strings, so `1`, `1.0`, `True` and `"1"` are all the key `"1"`
  in the browser. Python's `1`, `1.0` and `True` are one key too, but `{1: "a", "1": "b"}` has two keys in Python
  and one in the browser. Reading keys back (`for k in d`, `d.keys()`, `d.items()`) gives strings: `k + 1` is
  a `TypeError` there (`"1" + 1`), `sorted()` of int keys sorts them as text. Write `int(k)` where you need the number: it works the
  same on both sides. (JSON does the same, so this is also what the server gets back from the browser:
  `json.dumps({1: "a"})` is `{"1": "a"}`.) A `None` key is `"null"`, as `json.dumps` writes it.
- **A whole float is an int.** `2.0` and `2` are the same number in JS: `str(10 / 2)` is `"5"` in the browser and
  `"5.0"` in Python, and `str(1e22)` is written with all its digits (`10000000000000000000000`), as Python writes
  the int, and `isinstance(2.0, float)` is `False` (`isinstance(2.0, int)` is `True`). Format numbers explicitly
  (`f"{x:.1f}"`) where it matters. The page keeps the server's text when it hydrates: `<li>{price}</li>` with
  `price = 2.0` shows `2.0` until `price` changes (other state changing doesn't touch it), as does an int past 2^53
  (below), also in text that mixes values (`<b>{price} {unit}</b>`).
- **Ints are exact up to ±(2^53 − 1)** (9007199254740991). A bigger int is held as the nearest float:
  `2 ** 53 + 1` is `9007199254740992` in the browser, and `2 ** 1000` loses its last digits. Its type never
  changes (it is still an `int`, never a float or a `bigint`); only its value is rounded. Keep big ids and money in
  cents below that, or send them as strings.
- **`nan` and `inf`** work as in Python in the browser (`float("nan") != float("nan")`, `str(float("inf"))` is
  `inf`), but JSON has no way to write them: sent to the server (RPC arguments, state) they arrive as `None`.
  `-0.0` arrives as `0`.
- **Text sent to the server is valid Unicode.** JavaScript can hold half of an emoji (a lone surrogate, from
  slicing UTF-16 in JS code you wrote yourself); the browser sends it as U+FFFD (`�`), as a UTF-8 decoder would.
- **A tuple is a list.** `(1, 2) == [1, 2]` is `True` in the browser, and `isinstance(t, list)` is `True` for a
  tuple.
