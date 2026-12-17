# Lyn Python: docs-only challenge (2026-12-17)

## 1. Summary

I built one app (`feedback/doc-challenge-2026-12-17/app/`) from the docs alone, scaffolded with `lynpy new`.
It contains:

- a heavy SSR page: 9 nested components, a recursive tree of 2,041 nodes 60 levels deep, long `if/elif`
  chains, nested conditionals, short-circuit markup, loops three deep with `break`/`continue`, and edge values
- a 10,000-row grid with filter (including `-term` exclusions), sort and paging computed on the server over
  RPC, plus a 10,000-row static table
- parsers: a CSV parser, a recursive-descent expression parser, mini-markdown, a JSON stats walker and
  query-string handling, through `@route` endpoints and RPCs
- a browser/server parity page with 191 Python expressions, plus error cases
- a nested-state kanban board (add, remove, reorder, move, edit, validate; server save compares stats)
- a 3-step wizard with state kept on the server under a cookie
- an RPC chain, `live()` across two tabs, rapid clicks, uploads with `call()` progress
- `@auth`, `@rate_limit` and session login (through a WSGI runner, see DC-19), custom 404, hostile-input
  echo pages, and the `DataTable` UI kit component

I drove the browser parts with headless Chrome 159 through the DevTools protocol (`app/tools/cdp.mjs`).

Server-side rendering, escaping, auth, CSRF, validation and the live transport are solid. The weak spot is the
Python-to-JS compiler:

- Ordinary Python (a variable named `new`, a tuple swap, two `except` clauses, a helper with `try`)
  compiles to JavaScript that is invalid or wrong, while `lynpy check` reports "No problems".
- The browser formats floats differently from the server, so the page text changes on hydration.
- Endpoint parameter binding shifts values into the wrong parameters.

| Category | High | Medium | Low | Total |
| --- | --- | --- | --- | --- |
| Bug | 4 | 6 | 2 | 12 |
| Parity | 1 | 5 | 1 | 7 |
| Security | 0 | 2 | 0 | 2 |
| Doc gap | 0 | 2 | 3 | 5 |
| Crash | 0 | 0 | 0 | 0 |
| Perf | 0 | 0 | 0 | 0 |
| Doc wrong | 0 | 0 | 0 | 0 |
| **Total** | **5** | **15** | **6** | **26** |

(The `lynpy check` traceback in DC-14 and the dead islands in DC-01 and DC-11 are filed under Bug and Parity,
not Crash.)

**Top 5**

1. **DC-01**: a handler local named `new`, `default` or `this` produces a JS `SyntaxError`, and every
   island on the page dies. `lynpy check` says "No problems".
2. **DC-02**: endpoint parameter injection shifts values. With `?b=2`, `a` gets `"2"`; `?sort=name` lands
   in `limit: int`.
3. **DC-03**: the browser renders floats PHP-style. `{0.1 + 0.2}` is `0.30000000000000004` from the server
   and becomes `0.3` on hydration; `1e21` becomes `1.0E+21`.
4. **DC-05**: in browser handlers, `except ValueError: … except TypeError:` collapses into one catch that
   always runs the first clause.
5. **DC-04**: `a[i], a[j] = a[j], a[i]` compiles to `let [] = [...]` and silently does nothing in the
   browser.

---

## 2. Findings

Paths in reproductions are relative to the app root unless they start with `docs/`. "Browser" means headless
Chrome 159 driven over CDP. The `tools/steps/*.json` files in the app are the exact scripts I ran.

### DC-01: Python names that are JS reserved words break the whole page's JavaScript

- **Category / severity:** Bug, High
- **Docs:** `docs/components.md:43`: "Local `def` handlers (multi-statement, `try/except`, `if/else` …)".
  No reserved-name restriction is documented. `docs/cli.md:11`: `lynpy check` "Compile & validate all
  `.lynpy` files".
- **Repro** (`repro/shared/ui/pages/kw.lynpy`):
  ```python
  def Kw():
      n = state(0)
      def go():
          new = n + 1
          default = 2
          this = 3
          n = new + default + this
      return <div><button onClick={go}>go</button><p>{n}</p></div>
  ```
- **Expected:** valid JS, or a compile error. **Actual:**
  ```
  $ lynpy check .
  No problems in 6 files (6 components, 1 server functions, 0 endpoints).
  $ lynpy compile ui/pages/kw.lynpy
  ... fn: (s, p, e) => { let new = __pe.py.add(s.n, 1); let default = 2; let this = 3; ...
  $ node --check kw.js
  SyntaxError: Unexpected token 'new'
  ```
  In the browser, `/board` (handler `move()` had `new = []`) logged `EXCEPTION: SyntaxError: Unexpected token
  'new'`, and no button on the page did anything. The error is in the single inline
  `<script data-lyn-components>`, so every island on the page dies.
- **Reproduced:** 3 times (browser on `/board`, `lynpy compile`, `node --check`).

### DC-02: Endpoint parameter injection shifts values into the wrong parameters

- **Category / severity:** Bug, High
- **Docs:** `docs/endpoints.md:17-22`: "Automatic parameter injection matches: URL path params (… auto-cast
  when annotated `: int`), Query string, JSON body, and form fields by parameter name".
- **Repro** (`ui/api/shift.lynpy`):
  ```python
  @route("/api/shift", method="GET")
  def shift(a: str = "A", b: str = "B", c: int = 7):
      return {"a": a, "b": b, "c": c}

  @route("/api/shift2/{item_id}", methods=["GET", "POST"])
  def shift2(item_id: int, request, limit: int = 10, sort: str = "id"):
      return {"item_id": item_id, "limit": limit, "sort": sort, "method": request.method}
  ```
- **Expected:** values bound by name. **Actual:**
  ```
  ?b=2        => {"a": "2", "b": "B", "c": 7}
  ?c=3        => {"a": 3, "b": "B", "c": 7}
  ?b=2&c=3    => {"a": "2", "b": 3, "c": 7}
  ?c=abc      => {"a": "abc", "b": "B", "c": 7}
  /api/shift2/9?sort=name           => {"item_id": 9, "limit": "name", "sort": "id", ...}
  POST /api/shift2/9 {"sort":"name"} => {"item_id": 9, "limit": "name", "sort": "id", ...}
  POST /api/shift2/abc  sort=name    => {"item_id": "abc", "limit": "name", "sort": "id", ...}
  ```
  Whenever an earlier optional parameter is absent, later values move into it, so an `int`-annotated
  parameter receives a `str`. Any endpoint with optional filters is affected. A non-numeric path segment for
  `item_id: int` also arrives as `"abc"` with HTTP 200.
- **Reproduced:** 14 requests, all consistent.

### DC-03: The browser formats numbers PHP-style; SSR text changes on hydration

- **Category / severity:** Parity, High
- **Docs:** `docs/browser-stdlib.md:5` ("Python Semantics Preserved in JS"); `:16` ("`str(1e-05)` is
  `1e-05`"). `docs/browser-stdlib.md:35-51` lists the browser differences, and this isn't one of them.
- **Repro** (`ui/pages/exp/nums.lynpy`):
  `vals = state([None, 0, -0.0, 2**53+1, 0.1+0.2, 1e21, 1e-7, 123456789.123456789, True, "", 2**64])`,
  rendered as `{v}|{repr(v)}|{str(v)}` in a keyed list.
- **Expected:** the same text as SSR. **Actual:** SSR from `curl`, then the same `<li>` in Chrome right after
  load (the block re-renders on hydration):
  ```
  SSR  '0.30000000000000004|0.30000000000000004|...'   browser '0.3|0.30000000000000004|...'
  SSR  '1e+21|1e+21|1e+21'                             browser '1.0E+21|1e+21|1e+21'
  SSR  '1e-07|...'                                     browser '1.0E-7|1e-07|1e-07'
  SSR  '123456789.12345679|...'                        browser '123456789.12346|123456789.12345679|...'
  SSR  '18446744073709551616|...'                      browser '1.844674407371E+19|18446744073709552000|...'
  SSR  '-0.0|-0.0|-0.0'                                browser '-0|0|0'
  ```
  A bare `{x}` float shows with 14 significant digits and `1.0E+21`-style exponents, which is PHP's format.
  `repr()` and `str()` don't have this problem. Users see the number change when the island hydrates.
- **Reproduced:** 2 times (two browser runs, plus the SSR `curl`).

### DC-04: Tuple assignment to subscripts is dropped in the browser (`a[i], a[j] = a[j], a[i]`)

- **Category / severity:** Bug, High
- **Docs:** `docs/components.md:43` (multi-statement handlers). No restriction is documented.
- **Repro** (`repro/shared/ui/pages/swap.lynpy`):
  ```python
  def go():
      cards = list(xs)
      i = 1
      j = 0
      cards[i], cards[j] = cards[j], cards[i]
      xs = cards
  ```
- **Expected:** the two items swap. **Actual:** `lynpy compile` emits
  `let [] = [__pe.py.getitem(cards, j), __pe.py.getitem(cards, i)];` and nothing is assigned. On `/board`,
  clicking ↑ on card 12 left the order `11,12,100` unchanged (`['up 12', '1:11=…,12=…,100=…']`). There's no
  error and no `lynpy check` warning.
- **Reproduced:** 2 times (browser on `/board`, and the compile output).

### DC-05: Several `except` clauses in a browser handler collapse into the first one

- **Category / severity:** Bug, High
- **Docs:** `docs/components.md:43`, `llms.txt:54` ("supports `try/except`").
- **Repro** (`ui/pages/exp/excepts.lynpy`):
  ```python
  try:
      sorted([1, "a"])
  except ValueError:
      r.append("ValueError")
  except TypeError:
      r.append("TypeError")
  ```
- **Expected:** `TypeError`, as in CPython (`CPython: ['TypeError']`). **Actual:** in the browser
  `['TypeError (single clause)', 'ValueError', ...]`. A lone `except TypeError:` catches it, so the browser
  does raise TypeError, but with two clauses the first one runs. The compiled JS has one
  `catch (__err) { return "ValueError"; }` for the whole chain, and `except Exception as ex` after it is
  dropped.
- **Reproduced:** 3 times (`/exp/excepts`, the parity error cases on `/parity`, and the compile output).

### DC-06: A helper the browser can't compile is silently left out, and calls become bare names (ReferenceError)

- **Category / severity:** Bug, Medium
- **Docs:** `docs/browser-stdlib.md:31`: "Any pure lowercase Python function … is automatically compiled to
  `__pe.fn.*`". `docs/components.md:31-34`: locals are computed in the browser "when their expression is
  something the browser can compute … A local assigned more than once, or one that calls the server, is
  computed only during server rendering." `docs/components.md:57`: RPC for "same `.lynpy` file".
- **Repro:** each of these compiles to a bare call (`run_all(...)`, `inner(...)`, `admin_stats()`) with no
  `__pe.fn.` definition:
  - a helper using `try/except` (`repro/shared/ui/pages/c.lynpy`: `texts: { "0": (s, p) => ((inner(s.n))) }`)
  - a helper using `type(r).__name__` (`run_all` in `/parity`)
  - a helper that calls a function which is also an RPC (`run_all` calls `run_case`, which a handler calls)
  - a handler calling a lowercase function defined in another `.lynpy` file (`admin_stats` in
    `ui/api/auth.lynpy` called from `ui/pages/secure.lynpy`)
- **Expected:** server-only computation, or a compile error. **Actual (browser):**
  ```
  console.error: [Lyn] <Parity> rendering block 0 failed: ReferenceError: run_all is not defined
  console.error: [Lyn] <Parity> rendering block 0 failed: ReferenceError: run_case is not defined
      at __pe.fn.run_all ...
  ```
  The block keeps its stale SSR text, and `lynpy check --format=json` returns
  `{"ok": true, ..., "errors": []}`.
- **Reproduced:** 4 variants, each in the compile output; 2 of them in the browser.

### DC-07: Strings are UTF-16 code units in the browser (len, index, find, sort, `<`)

- **Category / severity:** Parity, Medium
- **Docs:** `docs/browser-stdlib.md:5-17`. The "Where the browser differs" list (`:35-51`) doesn't mention
  strings. `:17` says `sorted()` orders "item by item" like Python.
- **Repro:** `/parity`. Each case runs through `run_case(op, a, b)` in SSR and in the browser.
- **Actual** (Python SSR vs browser):
  ```
  len('😀')            PY=1   BROWSER=2
  len('👨‍👩‍👧')          PY=5   BROWSER=8
  len('🇨🇦')            PY=2   BROWSER=4
  '😀ab'[1]            PY='a' BROWSER='\ude00'   (a lone surrogate)
  '😀abc'.find('a')    PY=1   BROWSER=2
  sorted(['é','😀','￿'])  PY=[... '￿', '😀']  BROWSER=[... '😀', '￿']
  '😀' < '￿'      PY=False BROWSER=True
  ```
  The parse page shows the user-visible effect. One CSV input gives `chars=14` on the server and `chars=15` in
  the browser, so `server == client` reads "DIFFERENT".
- **Reproduced:** 2 browser runs of `/parity`, and 1 on `/parse`.

### DC-08: String methods behave differently in the browser

- **Category / severity:** Parity, Medium
- **Docs:** `docs/browser-stdlib.md:24` lists these methods as compiled, and none of them appears among the
  differences.
- **Actual** (`/parity`, Python vs browser):
  ```
  "hello world's end".title()      PY="Hello World'S End"       BROWSER="Hello World's End"
  "o'neil mcdonald-smith".title()  PY="O'Neil Mcdonald-Smith"   BROWSER="O'neil Mcdonald-smith"
  '3rd street'.title()             PY='3Rd Street'              BROWSER='3rd Street'
  'ǆemal'.capitalize()             PY='ǅemal'                   BROWSER='Ǆemal'
  '\x1cx\x1f'.strip()              PY='x'                       BROWSER='\x1cx\x1f'
  'a\x1cb'.split()                 PY=['a','b']                 BROWSER=['a\x1cb']
  'a\nb\r\nc\rd\x0be f\x85g'.splitlines()  PY=[a..g] (7)   BROWSER=['a','b','c','d\x0be f\x85g']
  'x\n'.splitlines()               PY=['x']                     BROWSER=['x', '']
  '²'.isdigit() / '١٢٣'.isdigit()   PY=True                      BROWSER=False
  'ßé'.isalpha() / '日本'.isalpha()  PY=True                      BROWSER=False
  '\x1c'.isspace()                 PY=True                      BROWSER=False
  'aaa'.replace('', '-')           PY='-a-a-a-'                 BROWSER='a-a-a'
  ```
  `'x\n'.splitlines()` and `isalpha()` on non-ASCII letters are likely to matter in real validation code.
- **Reproduced:** 2 browser runs.

### DC-09: Errors Python raises don't happen in the browser

- **Category / severity:** Parity, Medium
- **Docs:** `docs/browser-stdlib.md:16-17` documents only that `int()`/`float()` raise `ValueError` and that
  `sorted()` raises `TypeError`.
- **Repro:** `/exp/excepts` and the `ERR_INPUTS` on `/parity`, run in a browser handler and compared with a
  server RPC.
- **Actual:**
  ```
  {"a": 1}["zz"]   browser: no KeyError, got None        server: KeyError
  [1][5]           browser: no IndexError, got None      server: IndexError
  1 / 0            browser: inf                           server: ZeroDivisionError
  1 // 0           browser: inf;   1 % 0 -> nan          server: ZeroDivisionError
  min([])          browser: None                          server: ValueError
  int("١٢")        browser: ValueError                    server: 12
  ```
  Validation code that relies on `KeyError` or `ZeroDivisionError` silently takes the success path in the
  browser.
- **Reproduced:** 2 times.

### DC-10: Format specs, `%` formatting, `!r`, `repr()` and `sum()` differ in the browser

- **Category / severity:** Parity, Medium
- **Docs:** `docs/browser-stdlib.md:13` ("f-strings & format specs"); `:15` (`"%s" % val`); `:23`
  (`format`, `repr`, `sum`).
- **Actual:**
  ```
  f"{1e21:.2f}"        PY='1000000000000000000000.00'  BROWSER='1e+21'
  format(255, "#b")    PY='0b11111111'                 BROWSER='255'
  format(1234.5, "e")  PY='1.234500e+03'               BROWSER='1234.5'
  "%s|%5.1f" % ("x", 3.14159)  PY='x|  3.1'            BROWSER='x|3.1'
  "%s|%5.1f" % (None, -2.25)   PY='None| -2.2'         BROWSER='None|-2.3'
  f"{s!r}"             compiles to __pe.py.fstr(s.s): quotes dropped (`longest=مرحبا` vs `longest='مرحبا'`)
  repr('​x​') PY="'\\u200bx\\u200b'"           BROWSER shows the raw zero-width characters
  sum([0.1]*10)        PY=1.0                           BROWSER=0.9999999999999999
  ```
  Unsupported specs are ignored silently.
- **Reproduced:** 2 browser runs; `!r` also in the compile output of `repro/shared/ui/pages/fconv.lynpy`.

### DC-11: Numbers lose fidelity through browser state and RPC; NaN or inf in `state()` kills the island

- **Category / severity:** Parity, Medium
- **Docs:** `docs/browser-stdlib.md:46` ("A whole float is an int") is the only number caveat.
  `llms.txt:87` says "Never pass non-JSON objects … to `state()`".
- **Actual:**
  - Integers above 2^53 are rounded with no warning: `9007199254740992 + 1` gives `9007199254740992` in the
    browser. Sending a state list back to `server_run_all` makes `f"{12345678901234567890:,}"` come out as
    `'12,345,678,901,234,567,000'` on the server.
  - `-0.0` from state arrives at the server as `0`: `str(-0.0)` is `'0'` and `-0.0 % 5` is `0`.
  - `1e16` arrives as the int `10000000000000000`.
  - `state(float("nan"))` renders `{"state": {"v": NaN, "w": Infinity}}`, which is invalid JSON, and the
    browser logs
    `[Lyn] <Nan> reading the server state (the island stays static) failed: SyntaxError: Unexpected token 'N'`.
    The server raises nothing.
- **Reproduced:** 2 times (`/parity` RPC column, `/exp/nan`).

### DC-12: `<textarea value={x}>` renders empty, before and after hydration

- **Category / severity:** Bug, Medium
- **Docs:** not documented for textarea. The docs' only binding pattern is `value={draft}`
  (`docs/components.md:40`).
- **Repro:** `<textarea id="csv" value={text} onInput={...}></textarea>` with a non-empty `text` state.
- **Actual:** SSR is `<textarea value="a,&quot;b ...">` with no content, so the box is empty. In Chrome,
  `textarea.value === ''` at load and after hydration (`textareaValueAtLoad => ''`), while the bound
  `<input>` next to it has the value. The first keystroke replaces the state with just that character
  (`[[' ']]`).
- **Reproduced:** 2 times (`/exp/helpers`, `/parse`).

### DC-13: SPA navigation always falls back to a full page load

- **Category / severity:** Bug, Medium
- **Docs:** `docs/pages.md:46`: "With `"navigation": "spa"` … internal `<a>` clicks swap page content in place
  while preserving layout islands and shared `context()`".
- **Repro:** a fresh `lynpy new` app (`repro/fresh`). Set `window.__m = 1` and click the header link.
  Steps: `tools/steps/spa4.json` and `spa5.json`.
- **Actual:** the page fetches the target with `X-Lyn-Navigate: 1` (200, `text/html`), then unloads it:
  ```
  [{'event': 'lyn:navigate'}, {'url': 'http://127.0.0.1:9233/', 'hdrs': {'Accept': 'text/html', 'X-Lyn-Navigate': '1'},
    'status': 200, 'ct': 'text/html; charset=utf-8', 'len': 28976, ...}, {'unload': 'http://127.0.0.1:9233/'}]
  ```
  After the click `window.__m` is `None`, and the server log shows two `GET /` per click. This happens for
  /about → /, / → /about, /about → /render, and with or without `--no-hot`. Every navigation costs two
  requests, and `context()` doesn't survive it.
- **Reproduced:** 5 times (scaffold app and my app, both directions, with and without HMR).

### DC-14: Module-level code that calls a same-file function raises NameError, and the error takes down every page

- **Category / severity:** Bug, Medium
- **Docs:** not documented. `docs/ui-components.md:88` shows module-level data
  (`ALL_ITEMS = [... for i in range(1, 236)]`).
- **Repro** (`repro/hoist/ui/pages/index.lynpy`):
  ```python
  def make() -> list:
      return [1, 2, 3]

  DATA = make()

  def Index():
      return <p>{len(DATA)}</p>
  ```
- **Actual:** `lynpy compile` puts `DATA = make()` above `def make()`, and loading the page fails with
  `NameError: name 'make' is not defined`.
  - The traceback points at line 10, while the real statement is on line 5. In the larger file it pointed
    at line 11 for a statement on line 22.
  - While one file is broken, every page returns `{"ok": false, "error": "name 'make_rows' is not defined"}`
    (HTTP 500, `application/json`), including the static `/about`.
  - `lynpy check .` prints a raw Python traceback instead of a diagnostic.
- **Reproduced:** 3 times.

### DC-15: An upload declared as an image with text bytes is accepted

- **Category / severity:** Security, Medium
- **Docs:** `docs/uploads-and-storage.md:29-30`: "`allowed_types=` must match both the declared type and, when
  known, the detected one. A file declared as an image whose bytes aren't a known image format is refused."
- **Repro:** the docs' own endpoint (`ui/api/upload.lynpy`, with
  `allowed_types=["image/*", "application/pdf", "text/plain"]`):
  ```
  curl -F 'file=@note.txt;type=image/png' /api/upload
  => {"ok": true, ..., "filename": "note.txt", "detected": "text/plain", "declared": "image/png", ...} [200]
  curl -F 'file=@note.txt;type=image/jpeg;filename=photo.jpg' /api/upload
  => {"ok": true, ..., "filename": "photo.jpg", "detected": "text/plain", "declared": "image/jpeg", ...} [200]
  ```
  The declared type and the detected type are each matched against the list separately. (HTML, SVG and XML
  disguised as PNG are refused correctly; see "What held up".)
- **Reproduced:** 3 times.

### DC-16: UTF-8 upload filenames are decoded as Latin-1

- **Category / severity:** Bug, Medium
- **Docs:** `docs/uploads-and-storage.md:33` (filename clean-up). Mangling is not mentioned.
- **Repro:** upload `résumé 😀.txt` from Chrome (DataTransfer plus `call()`, `tools/steps/upload.json`) or
  as a raw multipart body.
- **Actual:** `Saved: rÃ©sumÃ© ð\x9f\x98\x80.txt (text/plain)`. The raw request gives
  `"filename": "rÃ©sumÃ© ð\u009f\u0098\u0080.txt"`.
- **Reproduced:** 2 times (Chrome and urllib).

### DC-17: Endpoints don't refuse invalid, too-deep or NaN JSON; the handler runs with `None`

- **Category / severity:** Bug, Medium
- **Docs:** `docs/endpoints.md:44`: "JSON bodies are parsed strictly: `NaN`, `Infinity` and numbers too big
  for a float make the body invalid". `docs/getting-started.md:74`: "JSON nested deeper than 64 levels is
  refused".
- **Repro:** `POST /api/json` (`def json_endpoint(request): return json_stats(request.json)`) and
  `POST /api/expr` (`def expr_endpoint(src: str, env: dict = None)`).
- **Actual:**
  ```
  depth 65 array        => {"depth": 1, ... "echo": null} [200]   (request.json is None)
  depth 100000 array    => {"depth": 1, ...} [200]
  {"x": NaN}            => {"depth": 1, ...} [200]
  {"x": 1e400}          => {"depth": 1, ...} [200]
  /api/expr  body "not json"  => {"ok": false, "error": "object of type 'NoneType' has no len()"} [500]
  /api/expr  {}               => same 500 (required `src: str` injected as None)
  /api/expr  {"src": 5}       => "object of type 'int' has no len()" [500] (no coercion to str)
  ```
  RPC refuses the same bodies with `400 {"ok": false, "error": "Invalid JSON payload"}`, which is what I
  expected for endpoints too. A body larger than 1 MiB gets 413, as documented.
- **Reproduced:** 7 requests.

### DC-18: RPC "typed argument coercion" doesn't enforce `list`, `dict` or `None`, and truncates floats

- **Category / severity:** Security, Medium
- **Docs:** `README.md:38`: "an async RPC … with typed argument coercion"; `llms.txt:87`.
- **Repro** (`ui/pages/exp/coerce.lynpy`): `def co_int(x: int)`, `co_str(x: str)`, `co_list(x: list)`, and so
  on, called via `POST /_lyn/rpc`.
- **Actual:**
  ```
  co_int(2.7)      => ["2", "int"]          (silently truncated)
  co_int(true)     => ["True", "bool"]
  co_int(null)     => ["None", "NoneType"]
  co_str(null)     => ["None", "NoneType"]
  co_str([1])      => ["'[1]'", "str", 3]   co_str({"a":1}) => "{'a': 1}"
  co_list("abc")   => ["'abc'", "str"]      co_list({"a":1}) => dict
  co_dict([])      => list                   co_dict("x")     => str
  co_float(true)   => bool
  co_int("0x10")   => 400 "Invalid argument 'x': expected int"  (int is checked; list/dict are not)
  ```
  The effect on a real function: `query_rows(null, ...)` gives `500 'NoneType' object has no attribute
  'strip'`. A function that takes `ids: list` and runs `[int(i) for i in ids]` would iterate the characters
  of a string an attacker sends.
- **Reproduced:** 30 requests.

### DC-19: No documented way to add middleware under `lynpy serve`; `@auth` sees the user but `req.user` stays `None`

- **Category / severity:** Doc gap, Medium
- **Docs:** `docs/endpoints.md:52-58` and `docs/auth-and-middleware.md:39-43` show
  `app = App.from_config("."); app.use(...)`, but `lynpy serve` (the documented dev server) gives no `app`.
- **Repro:**
  - In `bootstrap.py`, `print(sorted(globals()))` gives `BOOTSTRAP globals: ['sys']`: no `app`.
  - Under `lynpy serve`, with a valid `lyn_session` cookie: `/secure` (`@auth("member")`) returns 200, but
    `GET /api/me` returns `{"user": null}`.
  - I made sessions work by writing `serve.py` (`App.from_config(".")`, `app.use(Auth.session_middleware(...))`,
    then `wsgiref` with threads). I found by trial that `App` is a WSGI callable, which no doc says. Under it,
    `/api/me` returns the user.
- **Reproduced:** 2 times.

### DC-20: Pages and RPCs can't read the query string, the request, cookies or the current user

- **Category / severity:** Doc gap, Medium
- **Docs:** `docs/pages.md:14` (only required path parameters). `docs/pages.md:52` documents
  `navigate("/?filter=high", shallow=True)` but not how to read `filter`.
- **Repro:** `def Query(q: str = "", page: int = 1, request=None)` at `/exp/query?q=hello&page=3` renders
  `''`, `1` and `NoneType`. An RPC `def who(x: int, request=None)` gets `"req": "NoneType"`.
- **Effect:** I had to put the grid's filter, sort and page in RPC state, and keep the wizard's server state
  behind `@route` endpoints and `call()`, because no page or RPC can see the wizard cookie.
- **Reproduced:** 2 times.

### DC-21: Edits to `bootstrap.py` aren't applied by the dev server

- **Category / severity:** Bug, Low
- **Docs:** `docs/cli.md:29`: "editing `.lynpy` files (or `lyn.json`, `bootstrap.py`, …) recompiles and
  updates open pages in place".
- **Repro:** start `lynpy serve`, then edit `bootstrap.py` to add `Live.channel("feed", ...)`.
- **Actual:** the server log never shows the new `BOOTSTRAP run` line. `/_lyn/live?...&stream=1` answers
  `: no channel`, and polling returns `"events": []` even with `since=0` after a publish. Both work after a
  restart. Adding the `bootstrap` key to `lyn.json` under a running server didn't run the file either.
- **Reproduced:** 2 times.

### DC-22: An exception in a page returns a JSON 500, and there's no documented error page

- **Category / severity:** Doc gap, Low
- **Docs:** `docs/pages.md:40-42` documents `not_found.lynpy` only. `docs/getting-started.md:72` (`debug`).
- **Repro:** `@route("/boom/{kind}")` raising
  `ValueError("<script>alert('boom')</script> ...")`, or `Page.redirect("https://evil.example/")`.
- **Actual:** `HTTP 500`, `content-type: application/json`,
  `{"ok": false, "error": "<script>alert('boom')</script> & </pre><img src=x onerror=alert(1)>"}`. This is
  safe because of the JSON content type and `nosniff`, but a browser visitor sees raw JSON, and no doc covers
  an HTML error page or how to customise it. The rejected external redirect is also a 500, which is
  documented as "raises".
- **Reproduced:** 3 times.

### DC-23: Smaller undocumented behaviours I had to discover by trial

- **Category / severity:** Doc gap, Low
  - **Raw body:** I found `request.body` by guessing; it isn't documented.
  - **`RpcError`:** `llms.txt:56` says "throw `RpcError(msg, status)` for client errors", but it isn't
    available in `.lynpy` without `from lyn import RpcError`. Without the import, a call ends in
    `500 {"error": "name 'RpcError' is not defined"}`.
  - **Repeated query keys:** the last value wins (`?tag=a&tag=b&tag=c` gives `"c"`). `tag: list` receives a
    str. `tag[]=` isn't supported.
  - **File names with `_`:** `ui/pages/exp/echo_rpc.lynpy` is served at `/exp/echo-rpc`, and
    `/exp/echo_rpc` is a 404.
  - **JSON depth:** the 64-level limit counts the RPC envelope, so an RPC argument can be at most 62 deep.
    The error is a generic `Invalid JSON payload` with no mention of depth.
  - **`: int` path parameters:** a non-numeric segment arrives as a `str`, so `/users/profile/abc` gives
    `'abc' str`. `docs/ui-components.md:93` hints at this; `docs/pages.md:14` doesn't.
- **Reproduced:** each once or more (outputs above).

### DC-24: `lynpy check` prints a `SyntaxWarning` for code the user didn't write

- **Category / severity:** Bug, Low
- **Repro:** `return <div html={"<b>trusted</b>..."} />` in `ui/pages/boom.lynpy`.
- **Actual:** `ui/pages/boom.lynpy:26: SyntaxWarning: "is" with 'str' literal. Did you mean "=="?`. The
  generated SSR code is `('' if (("<b>trusted</b>...")) is None or ...`. Users can't act on the warning.
  It is printed on every `check` and `serve` start.
- **Reproduced:** 4 times.

### DC-25: A pure helper can't be reused synchronously from a handler, so client validation must be inlined

- **Category / severity:** Doc gap, Low
- **Docs:** `docs/components.md:57` (a handler call becomes an RPC) and `docs/browser-stdlib.md:31` (helpers
  are markup-only).
- **Repro:** `/board`. `add_card()` calls `validate_title()` and `parse_tags()`, and the compiled JS has
  `callServer("validate_title"...)` and `callServer("parse_tags"...)`. The "client-side" validation is a
  network round trip.
- **Effect:** the documented way to share validation between the browser and the server doesn't exist; the
  docs could say so and show the inline pattern.
- **Reproduced:** 1 time (compile output and network).

### DC-26: Rapid repeated clicks once showed a stale RPC result

- **Category / severity:** Parity, Low (intermittent)
- **Docs:** `docs/components.md:61` documents race protection for `call()`; nothing is said for direct RPC
  calls.
- **Repro:** `/live`. Click `hit` (`last = bump_counter()`) 50 times and `hit atomic` 50 times without
  waiting, in a second tab while another tab is open.
- **Actual (1st run):** `clicks: 50, last: 45` while the server counter was at 50 (the next call returned
  51), so an older response was applied last. 10 later rounds of 50 to 100 clicks all ended correct.
- **Reproduced:** 1 of 11 rounds.

---

## 3. What held up

- **Escaping:**
  - Server rendering escaped text, attributes, `<title>` and `<meta>` for all 11 payloads that reached the page
    (3 of 14 contained `/` and hit the custom 404, which escaped them too).
  - `href`, `src`, `action`, `formaction` and `<iframe src>` became `about:blank` for `javascript:`,
    ` JaVaScRiPt:`, `java\tscript:`, `vbscript:` and `data:text/html`.
  - Island state JSON escapes `<`, `>` and `&`, so a `</script>` payload can't break out.
  - In the browser, reactive `href` updates were sanitized for 17 inputs, including
    `DATA:text/html;base64,…`, `data:image/svg+xml,…` and `\x01javascript:`.
  - Context values and RPC results containing `<b>` and `<script>` rendered as text.
- **Heavy SSR:**
  - 9 nested components with children passed to the bottom level.
  - The recursive `TreeNode` (2,041 nodes, depth 60) rendered in about 40 ms.
  - `if/elif` chains of 18 branches, nested ternaries, `{x and <p/>}` / `{x or <p/>}` (React-like: `0`
    renders, `True`, `False` and `None` don't), three-deep comprehensions with filters, and keyed lists.
  - All matched Python.
- **Server performance:**
  - 10,000-row static table: 0.13 s and 724 KB.
  - Filtering, sorting and paging 10,000 rows in an RPC: about 18 ms.
  - 200 RPCs: 4.2 s sequential with the full filter, 0.38 s with 50 at once for a trivial function.
  - 1.6 MB of CSV parsed in 0.28 s, and 8 MB in 1.34 s (my parser, linear).
  - Nothing was pathological.
- **Browser performance:**
  - Paging 500 rows: 35 ms.
  - Sorting 500 rows: 27 ms.
  - A 1,000,000-character string round-tripped through state and RPC in 62 ms.
- **Parsing endpoints:** CSV with quotes, `""`, embedded newlines and CRLF matched the stdlib `csv` module.
  The expression parser (precedence, right-associative `**`, ternary, functions) gave the right values and
  clean 422 errors through `RpcError`. Unicode such as RTL, combining marks, ZWJ, flags, BOM and `\u0000` in
  keys survived JSON, and big ints and `-0.0` survived JSON endpoints.
- **Limits:**
  - JSON bodies over 1 MiB get 413.
  - Query strings and URLs over about 65 KB get 414.
  - An invalid `%ff` becomes `�`.
  - An upload over `max_bytes` gets 413.
- **`validate()`:** all 28 rule checks behaved as documented. This includes `integer|max:10` comparing the
  number, exact comparison of large ints, list-length `max`, the unknown rule `requird` raising, and `in:`
  being case- and space-sensitive.
- **Auth:**
  - `@auth` page redirects to `/login`; RPCs get 401 for guests and 403 for a member calling an admin
    function.
  - A tampered session token is ignored.
  - `Auth.revoke_session` takes effect at once.
  - `@rate_limit(max=5, per=60)` returns 429 with `Retry-After: 60`.
  - RPC calls without `X-Lyn-Rpc` are refused.
  - Cross-site multipart posts are refused with 403 (`Origin` or `Sec-Fetch-Site`).
  - Studio and HMR return 404 for a foreign `Host`, `*.nip.io` or `X-Forwarded-For`.
- **Uploads:**
  - HTML disguised as PNG, SVG, and XML in `.txt` are refused with 415.
  - Traversal, NUL and control characters are stripped from names.
  - `x.txt.php` is refused.
  - `safe_name()` gives random names; files are created `0600`.
- **Multi-step flows:**
  - The 3-step wizard worked end to end in Chrome: client checks, server 422s, a 409 for skipped steps, and
    the summary loaded via `call()` and `onMount`.
  - Two interleaved cookie sessions stayed isolated.
  - The RPC chain (expression, then expression, then CSV) worked.
  - The kanban board's add, validate, shift, bump, rename and remove all worked (except DC-04), and the
    browser stats matched the server's after a save.
  - `live()` pushed a post from tab B to tab A by polling with ETag 304. SSE (`stream=1`) delivered events,
    and private channels were denied to guests.
- **DataTable (`lynpy ui:add`):** 2,000 rows with accents, emoji and `<b>`. Numeric sort, name sort and emoji
  search matched Python's `sorted()`.
- **Compile errors:** a broken tag returned the documented `500 <title>Lyn error</title>` page, `/_lyn/hmr`
  changed its hash, `--format=github` gave
  `::error file=…,line=2,col=28::Mismatched closing tag </div>; expected </p>`, and removing the file
  recovered at once.

## 4. Not tested

- **HMR state-preserving swaps and the CSS hot-swap in the browser:** time. I checked only the `/_lyn/hmr`
  hash and the compile-error page.
- **`navigate()`, `shallow=` / `replace=`, and reactive `Page.redirect` in the browser:** time, and SPA swaps
  don't happen at all (DC-13).
- **Queue, Schedule, Mail, Admin console, microservices (`--split`), ASGI, FastAPI, Flask and Django
  adapters, S3, the LSP and `AppTester`:** outside the brief's focus, and time.
- **`max_live_streams` and the 429/503 limits per client:** I didn't open 200 streams.
- **Real slow-network upload progress:** on localhost every upload jumped straight to 100%.

## 5. Environment

- macOS 26.7.1 (25G241), arm64
- Python 3.15.2 (`/opt/homebrew/bin/python3`, venv inside the app, `pip install -e <WORKTREE>`)
- `lynpy version`: `lyn-python 0.2.0 (Python 3.15.2)`
- Worktree commit `e860a40543411d2b35bd23293cf50c9883cc8e69` (branch `doc-challenge`)
- Google Chrome 159.0.8154.60 (headless, CDP on 9239); Node v24.11.0 for the CDP driver
- Servers: `lynpy serve` on 9230 (main), 9232 (`--no-hot`), 9233 (fresh scaffold); `serve.py` WSGI on 9231.
  All were stopped at the end.

## 6. Reading log

Framework files I opened, in order:

1. `README.md`
2. `llms.txt`
3. `SECURITY.md`
4. `docs/getting-started.md`
5. `docs/components.md`
6. `docs/pages.md`
7. `docs/endpoints.md`
8. `docs/context.md`
9. `docs/browser-stdlib.md`
10. `docs/cli.md`
11. `docs/snippets.md`
12. `docs/live.md`
13. `docs/auth-and-middleware.md`
14. `docs/uploads-and-storage.md`
15. `docs/studio-lsp-testing.md`
16. `docs/wsgi-asgi-frameworks.md`
17. `docs/database.md`
18. `docs/cache.md`
19. `docs/ui-components.md`
20. `docs/queue-and-schedule.md`
21. `docs/microservices.md`
22. `docs/admin.md` (lines 1-60, 120-240, 280-320)

I also grepped `docs/*.md`, `README.md` and `llms.txt` for API names and line numbers. I didn't open
`docs/mail.md`, and there is no `CHANGELOG*`.

Other things I looked at, as the rules allow:

- `lynpy` CLI output (`--help`, `new`, `serve`, `check`, `list`, `compile`, `ui:add`, `version`) and the
  Python tracebacks the server printed to its log. Those name framework files; I didn't open any of them.
- HTTP responses, including `/_lyn/assets/nav.js` as the browser receives it. I grepped it once for the
  reload call while investigating DC-13.
- Files generated in my app: `ui/components/DataTable.lynpy` from `lynpy ui:add`.

**Rule slip:** while checking the worktree's git state before writing this report, I ran `ls feedback`.
That listed the names inside `feedback/` (`feedback1.md`, `hardening-baseline.md`, `hardening-round2.md`,
`probes`). I didn't open, read or search any of them. Nothing else outside the allowed files was listed or
read.
