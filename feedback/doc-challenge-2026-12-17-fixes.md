# Docs-only challenge (2026-12-17): fixes

Fixes for every finding in [doc-challenge-2026-12-17.md](doc-challenge-2026-12-17.md), on the branch
`doc-challenge-fixes`. Each fix has a regression test that fails on `origin/main` and passes now. Run against a
`git archive origin/main` copy, the new test files fail there as expected: `test_doc_challenge_compiler.py` 27 of 27,
`test_browser_stdlib.py` 11 of 11, `test_doc_challenge_server.py` 17 of 19 (the other two check documented
behaviour that was already right: decision 7 and the WSGI example).

Test counts: 252 before, 310 after (`python -m unittest discover -s tests`, all passing on Python 3.10, 3.13 and 3.15; one test is skipped on 3.10).
`tests/test_parity.py` runs 190 fixtures in both Python and the browser (89 before), and pins 9 documented
differences.

## Findings

| Finding | Status | Reason | Files changed | Test |
| --- | --- | --- | --- | --- |
| DC-01 JS reserved words as names | Fixed | The compiler renames locals, parameters, loop and `except` names that are JS reserved words, browser globals or the compiled code's own names (`s`, `p`, `e`, `el`) | `lyn/compiler/py_to_js.py` | `test_doc_challenge_compiler.BrowserCodeRunsAsPythonTest.test_dc01_*`, parity cases |
| DC-02 endpoint parameters shift | Fixed | Parameters are bound by name only; a missing required one is a 400; values are checked against the annotation | `lyn/project.py`, `lyn/runtime/server_registry.py`, `docs/endpoints.md` | `test_doc_challenge_server.test_dc02_*` |
| DC-03 browser formats floats PHP-style | Fixed (one part needs a shared runtime change) | `str()`, f-strings and text nodes use Python's float `str()`; the text the server rendered is kept on hydration, except a whole float (`2.0`) and an int above 2^53, which need the `blocks.js` change below | `runtime/py.js`, `runtime/lyn.js`, `docs/browser-stdlib.md` | `test_browser_stdlib.test_dc03_numbers_display_as_python_writes_them` |
| DC-04 `a[i], a[j] = a[j], a[i]` dropped | Fixed | Tuple assignment to any target (items, attributes, nested, starred) through `py.unpack` and a temporary | `lyn/compiler/py_to_js.py`, `runtime/py.js` | `test_dc04_tuple_assignment_to_items_and_unpacking`, parity cases |
| DC-05 several `except` clauses collapse | Fixed | One `catch`, then each clause in order by `py.exc_match` (class hierarchy, tuples, `as`), re-raise when none matches; `else`, `finally`, bare `raise` | `lyn/compiler/py_to_js.py`, `runtime/py.js` | `test_dc05_several_except_clauses_else_finally_and_reraise`, `test_dc05_an_error_no_clause_catches_goes_on_up` |
| DC-06 helper silently left out, bare calls | Fixed | Browser code is compiled on demand; anything it can't run (a helper that calls an RPC, a cross-file function, an import, an unknown name, a decorated helper) is a CompileError with file:line in `check`, `compile` and `serve` | `lyn/compiler/js_emitter.py`, `lyn/compiler/py_to_js.py`, `lyn/compiler/analyzer.py` | `CompileErrorsInsteadOfBrokenJsTest.*` |
| DC-07 strings are UTF-16 units | Fixed | Code-point `len`, indexing, slicing, `find`, ordering | `runtime/py.js` | `test_browser_stdlib.test_dc07_strings_are_code_points` |
| DC-08 string methods differ | Fixed | Python whitespace, line boundaries, Unicode classes, `title()`, `replace("")` | `runtime/py.js` | `test_dc08_string_methods_match_python`, `test_dc08_unicode_predicates_across_the_bmp` |
| DC-09 Python errors don't happen in the browser | Fixed | `KeyError`, `IndexError`, `TypeError`, `ValueError`, `ZeroDivisionError` (`/` too), `OverflowError`, with Python's class name | `runtime/py.js`, `lyn/compiler/py_to_js.py` | `test_dc09_python_errors_are_raised_in_the_browser`, parity cases |
| DC-10 format specs, `%`, `!r`, `repr()`, `sum()` | Fixed | Full format-spec mini-language, `%`-formatting, `!r/!s/!a`, compensated `sum()` | `runtime/py.js`, `lyn/compiler/py_to_js.py` | `test_dc10_*` |
| DC-11 number fidelity, NaN kills the island | Fixed | NaN/±Inf are written as `null` in all JSON the server sends; lone surrogates go to the server as U+FFFD; the 2^53 and `-0.0` limits are documented | `lyn/_json.py`, `lyn/http/response.py`, `runtime/py.js`, `docs/browser-stdlib.md`, `docs/endpoints.md` | `test_dc11_nan_and_infinity_are_written_as_null`, `test_dc11_strings_sent_to_the_server_are_valid_unicode` |
| DC-12 `<textarea value>` renders empty | Fixed | SSR writes the value as the textarea's content; the browser binds `value` as for `<input>` | `lyn/compiler/py_emitter.py`, `lyn/runtime/raw_html.py`, `docs/components.md` | `test_dc12_textarea_value_is_its_content` |
| DC-13 SPA navigation always reloads | Fixed | Not a `nav.js` bug: Python's page renderer didn't write the markup in-place navigation needs. It now writes it as PHP's renderer does: the body in `<lyn-slot data-pe-slot="">`, each layout's children in its own slot, `<meta name="lyn-layouts">` and `<meta name="lyn-version">` (a runtime fingerprint) | `lyn/project.py`, `lyn/runtime/browser_runtime.py`, `docs/pages.md` | `test_browser_stdlib.test_dc13_spa_navigation_swaps_the_page_in_place`, `test_dc13_spa_navigation_without_a_layout_and_after_a_runtime_change` (both also pass with the new shared `nav.js` from the PHP branch) |
| DC-14 module code order, NameError, raw traceback | Fixed | Module-level code runs in file order; generated lines map back to `.lynpy` lines; an error while a file loads is a CompileError at its line (`check`, `serve` print `file:line:col`) | `lyn/compiler/py_emitter.py`, `lyn/project.py`, `lyn/cli.py`, `docs/browser-stdlib.md`, `docs/cli.md` | `PythonSideFixesTest.test_dc14_*` |
| DC-15 text accepted as an image | Fixed | An `image/*` upload's bytes are checked | `lyn/http/uploaded_file.py`, `docs/uploads-and-storage.md` | `test_dc15_text_declared_as_an_image_is_refused` |
| DC-16 UTF-8 file names read as Latin-1 | Fixed | Multipart file names are decoded as UTF-8 | `lyn/http/request.py` | `test_dc16_utf8_upload_file_names` |
| DC-17 invalid, too-deep or NaN JSON accepted | Fixed | A 400 with the documented `{"ok": false, "error": "Invalid JSON payload: ..."}` on endpoints, RPC and `request.json` | `lyn/http/request.py`, `lyn/http/app.py`, `docs/endpoints.md`, `docs/getting-started.md` | `test_dc17_*` |
| DC-18 RPC argument coercion too loose | Fixed | `int`/`float`/`str`/`bool`/`list[...]`/`dict[...]` checked, `None` only when Optional; a 400 naming the argument | `lyn/runtime/server_registry.py`, `README.md`, `docs/endpoints.md` | `test_dc18_rpc_arguments_are_checked_against_their_annotations` |
| DC-19 middleware under `lynpy serve`, `req.user` | Fixed | `bootstrap.py` gets `app` and `project`; `request.user` is set from the session cookie | `lyn/project.py`, `lyn/http/app.py`, `docs/auth-and-middleware.md` | `test_dc19_bootstrap_gets_the_app_and_request_user_is_set` |
| DC-20 pages and RPCs can't read the request | Fixed | A `request=None` parameter gets the request (query, cookies, user); defaulted page parameters are deliberately never set from the URL | `lyn/project.py`, `lyn/runtime/server_registry.py`, `docs/pages.md` | `test_dc20_pages_and_rpcs_get_the_request` |
| DC-21 bootstrap edits not applied | Fixed | `lynpy serve` re-runs a saved `bootstrap.py`, replacing the middleware the previous run added | `lyn/project.py`, `docs/cli.md` | `test_dc21_an_edited_bootstrap_runs_again` |
| DC-22 JSON 500 for a page exception | Fixed | HTML 500 page (details only in debug); documented, with external redirects | `lyn/http/app.py`, `docs/pages.md` | `test_dc22_an_exception_in_a_page_is_an_html_500` |
| DC-23 smaller undocumented behaviours | Fixed | `: int` path segment that isn't one is a 404; `RpcError` needs no import; depth error says so; `request.body`, repeated keys, kebab-case file names documented | `lyn/project.py`, `lyn/runtime/helpers.py`, `docs/endpoints.md`, `docs/pages.md` | `test_dc23_*` |
| DC-24 `SyntaxWarning` for generated code | Fixed | `html={...}` compiles through `RawHtml.inner_html()`, without `is` on a literal | `lyn/compiler/py_emitter.py`, `lyn/runtime/raw_html.py` | `test_dc24_no_syntax_warning_for_markup_the_user_did_not_write` |
| DC-25 no browser-side shared validation | Doc fixed | A module-level function a handler calls is an RPC by design; a `def` inside the component runs in the browser, and the docs now show that pattern (nested defs now support keywords, defaults, `try`) | `docs/components.md`, `llms.txt`, `lyn/compiler/py_to_js.py` | `test_dc25_a_def_inside_the_component_runs_in_the_browser` (the docs example) |
| DC-26 stale RPC result after rapid clicks | Doc fixed | Direct RPC calls run concurrently and apply as each response arrives; the docs say so and point to `call()`, which drops a superseded response | `docs/components.md`, `llms.txt` | (behaviour unchanged) |

Counts: **24 Fixed** (one, DC-03, with a part that needs a shared runtime change), **2 Doc fixed**, **0 Not a bug**,
**0 Left open**.

### Cross-port decisions

| Decision | Status |
| --- | --- |
| 1. Never emit code the browser can't run | Fixed: compile errors with file:line (DC-06); loops, annotated locals, tuple swaps, multi-clause `try`, chained assignment, keyword arguments, nested defs supported; names renamed (DC-01). `tests/test_doc_challenge_compiler.py` also parses the compiled JS of every `.lynpy` file in the repository |
| 2. One broken island never takes down others | Fixed: each island hydrates in its own `try` (`report(err, name, "hydrating")`), `test_decision2_one_broken_island_does_not_stop_the_others`. A syntax error in the shared inline script would still stop all of them; decision 1 is what prevents that |
| 3. Floats, big ints, formatting | Fixed (DC-03, DC-10, DC-11); whole floats and ints above 2^53 still change on hydration until the shared `blocks.js` change |
| 4. Strings are code points; lone surrogates | Fixed (DC-07; U+FFFD both in the browser's JSON and on the server, `test_decision4_lone_surrogate_reads_as_replacement_character`) |
| 5. Malformed / too-deep JSON is a 400 | Fixed (DC-17) |
| 6. NaN/±Inf in JSON output are `null` | Fixed (DC-11) |
| 7. Deep recursion fails only that request | Not a bug: it already did; now documented (components nest at least 150 levels) and tested, `test_decision7_too_deep_rendering_fails_only_that_request` |
| 8. `serve` runs the documented app setup | Fixed (DC-19, DC-20, DC-21) |

## Upgrade notes

Browser code (handlers, helpers that markup calls, component templates):

- Code the browser can't run is now a **compile error** (`lynpy check`, `compile`, `serve`) instead of JavaScript
  that failed in the page: a helper that calls an RPC used in markup that changes, a function of another file called
  from a handler, an imported or reassigned module name, an unknown name or method, a decorated helper used in
  reactive markup, `global`, `with`, `for ... else`, set methods. Run `lynpy check` after upgrading.
- Python semantics where JavaScript's used to apply: `/`, `//`, `%` raise `ZeroDivisionError`; `<`, `<=`, `>`, `>=`
  compare lists item by item and raise `TypeError` for mixed types; lookups, `pop`, `remove`, `index`, `len`, `+`,
  `join`, `in`, `int()`, `float()` raise Python's errors where they returned something; `range()`/slices with step 0
  and `split("")` raise `ValueError`; `k + 1` over int dict keys is a `TypeError`.
- Numbers display as Python writes them, strings are code points, `sum()` of floats is compensated.
- A refused server call raises `RpcError` in the handler (`type(ex).__name__` was `Exception`); `except Exception`
  still catches it.
- Names that are JS reserved words are renamed in the compiled JS (generated code changes, behaviour doesn't).

Server:

- Module-level statements of a `.lynpy` file run where they are in the file, between its functions, as in Python.
  An exception while a file loads is a `CompileError` at that line (it was the raw exception); `lynpy serve` prints
  it and exits with status 1 at startup.
- `<textarea value={x}>` renders `x` as its content and no `value` attribute.
- Endpoint arguments are bound by name. A value that doesn't fit its annotation is a 400, and a missing required
  parameter is a 400 instead of `None`.
- A non-numeric segment for an `int` (or `float`, `bool`) path parameter is a 404, on pages and endpoints.
- RPC arguments are checked strictly: `int` refuses `2.7` and `True`; `None` is refused unless the annotation is
  Optional or the default is `None`; `str` refuses lists and dicts; `list` and `dict` are enforced; `bool` refuses
  unknown strings.
- `request.json` raises a 400 for an invalid `application/json` body (it returned `None`); the RPC error text says
  why (`Invalid JSON payload: nested deeper than 64 levels`).
- NaN and ±Inf in JSON output are written as `null`.
- A text file declared `image/*` is refused even when `text/plain` is allowed; upload file names are read as UTF-8.
- Pages and RPC functions can take `request`; `request.user` is set from the `lyn_session` cookie without middleware.
- `bootstrap.py` has `app` and `project`, and is re-run on save under `lynpy serve`.
- An exception in a page is an HTML 500 for any non-JSON client.
- `RpcError` and `ValidationError` are available in `.lynpy` files without an import.
- SPA navigation works (`"navigation": "spa"`): the body and each layout's children are wrapped in
  `<lyn-slot data-pe-slot>` elements (`display: contents`; a selector like `body > div` no longer matches), and pages
  carry `<meta name="lyn-layouts">` and `<meta name="lyn-version">`.

## Needs a shared runtime change

- `runtime/blocks.js`: In `adopt()`, keep the server's text on first render: after `v.el = node`, add `if (v.tag === null) return;`. Without it, hydration rewrites whole floats (`2.0` becomes `2`) and ints above 2^53.

## Left open

Nothing. Notes:

- `tests/test_hardening_round2.test_h37_dev_server_refuses_malformed_headers` failed once in seven runs of that
  file (it passed the other six and in every full-suite run). It is a timing-dependent socket test of the dev
  server, which these changes don't touch.
- A `test_admin_panel` rate-limit failure seen while the work was in progress (429 expected, 401 got) doesn't reproduce: the
  module and the full suite pass.
