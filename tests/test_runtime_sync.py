"""The browser runtime files lyn-python copies from Lyn PHP (blocks.js, call.js, components.js, hmr.js), run in Node
with lyn-python's own lyn.js on pages the framework rendered (tests/js/runtime_sync.js):

- call()'s 7th and 8th values, error_data and code: what a failed response said beyond its message (a 422's
  per-field errors) and the HTTP status of the last response
- hydration keeps the server's text of a number the browser writes another way (2.0, an int past 2^53) in blocks
- one island that throws doesn't stop the others (lyn.guard(), register(), update(), extend()), nor one component
  script that fails after an SPA navigation or a hot reload (lyn-python's own nav.js runScript())
- __pe.h never makes a <script> or <base>, nor anything for what isn't a tag name
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import unittest
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lyn.compiler.file_compiler import FileCompiler
from lyn.runtime.browser_runtime import DIST_DIR
from test_feedback1_security import call, make_app, rpc

NODE = shutil.which("node")
REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

CALL_PAGE = '''
from lyn.http import Response

@route("/api/save", method="POST")
def save(title: str = ""):
    return validate({"title": title}, {"title": "required|min:3"})

@route("/api/created", method="POST")
def created():
    return Response.json({"id": 7}, status=201)

def rename(title: str):
    raise ValidationError({"title": ["is taken"]})

def Form():
    title = state("ab")
    data, status, error, loading, send, _, error_data, code = call("/api/save", method="POST", body={"title": title}, lazy=True)
    _, _, _, _, rn, _, rn_errors, rn_code = call(lambda: rename(title), lazy=True)
    made, _, _, _, create, _, made_errors, made_code = call("/api/created", method="POST", lazy=True)
    return <div>
        <button id="save" onClick={lambda: send()}>Save</button>
        <button id="rename" onClick={lambda: rn()}>Rename</button>
        <button id="create" onClick={lambda: create()}>Create</button>
        <button id="offline" onClick={lambda: create("/api/unreachable")}>Offline</button>
        <p id="status">{status}</p>
        <p id="err">{error}</p>
        <p id="fields">{error_data["errors"]["title"][0] if error_data else ""}</p>
        <p id="code">{code}</p>
        <p id="rpc">{rn_code} {rn_errors["errors"]["title"][0] if rn_errors else ""}</p>
        <p id="created">{made_code} {made["id"] if made else ""} {"none" if made_errors is None else "set"}</p>
    </div>

def Index():
    return <main><Form /></main>
'''

NUMBERS_PAGE = '''
def Index():
    vals = state([2.0, 2**60 + 1, -0.5])
    big = state(2**60 + 1)
    whole = state(2.0)
    show = state(True)
    n = state(0)
    other = state(0)
    return <div>
        <ul>{[<li>{v}</li> for v in vals]}</ul>
        {<p><b>{whole}</b> <u>{big}</u></p> if show else <i>hidden</i>}
        {<p id="mixed">{whole} {big}</p> if show else None}
        {<p id="twice">{n}{n}</p> if show else None}
        <p id="bound">{whole}</p>
        <p id="other">{other}</p>
        <button id="add" onClick={lambda: (vals := vals + [3.5])}>add</button>
        <button id="bump" onClick={lambda: (whole := whole + 1)}>bump</button>
        <button id="inc" onClick={lambda: (n := n + 1)}>inc</button>
        <button id="poke" onClick={lambda: (other := other + 1)}>poke</button>
    </div>
'''

ISOLATION_PAGE = '''
def Before():
    n = state(0)
    return <button id="before" onClick={lambda: (n := n + 1)}>{n}</button>

def Bad():
    items = state([{"name": "server"}])
    return <ul>{[<li>{i["name"]}</li> for i in items]}</ul>

def After():
    n = state(0)
    return <button id="after" onClick={lambda: (n := n + 1)}>{n}</button>

def Divide():
    n = state(1)
    return <button id="div" onClick={lambda: (n := n - 1)}>{10 // n}</button>

def Index():
    return <main><Before /><Bad /><After /><Divide /></main>
'''


@unittest.skipIf(NODE is None, "node not installed")
class RuntimeSyncTest(unittest.TestCase):
    def _app(self, source: str) -> tuple[str, Any]:
        root, app = make_app({"ui/pages/index.lynpy": source})
        self.addCleanup(shutil.rmtree, root, True)
        return root, app

    @staticmethod
    def _page(res: Any) -> dict[str, Any]:
        return {"status": res.status, "headers": dict(res.headers), "body": res.body_string}

    def _scenario(self, name: str, pages: dict[str, Any]) -> str:
        script = os.path.join(REPO, "tests", "js", "runtime_sync.js")
        out = subprocess.run([NODE, script, name, "/dev/stdin", DIST_DIR], input=json.dumps(pages), capture_output=True, text=True, timeout=120)
        return out.stdout.strip() + out.stderr.strip()

    def test_call_error_data_and_code_slots_compile(self) -> None:
        cf = FileCompiler.compile_source(CALL_PAGE, file="form.lynpy")
        # call.js names them errorData and code; Python unpacks them as the 7th and 8th values
        self.assertIn('"errorData": "error_data", "code": "code"', cf.js_code)
        self.assertIn('"errorData": "rn_errors", "code": "rn_code"', cf.js_code)
        # (the 6th, progress, is skipped with _: the call stays a fetch, not an XHR)
        self.assertNotIn('"progress"', cf.js_code)
        self.assertIn('__lyn.guard("Form", () => { __lyn.register("Form", {', cf.js_code)

    def test_call_error_data_and_code_in_the_browser(self) -> None:
        _, app = self._app(CALL_PAGE)
        page = call(app, "GET", "/", {"accept": "text/html"})
        self.assertEqual(page.status, 200, page.body_string)
        # The server renders the values a call has before it runs: no error_data, code 0
        self.assertIn('"error_data": null, "code": 0', page.body_string)
        self.assertIn('<p id="code"><!--pe:t:3-->0<!--/pe:t:3--></p>', page.body_string)
        json_post = {"content-type": "application/json"}
        save = call(app, "POST", "/api/save", json_post, json.dumps({"title": "ab"}))
        self.assertEqual(save.status, 422)
        self.assertEqual(json.loads(save.body_string)["data"], {"errors": {"title": ["must be at least 3 characters"]}})
        rename = rpc(app, "rename", ["ab"])
        self.assertEqual(rename.status, 422)
        created = call(app, "POST", "/api/created", json_post, "{}")
        self.assertEqual(created.status, 201)
        pages = {"/": self._page(page), "/api/save": self._page(save), "/_lyn/rpc": self._page(rename), "/api/created": self._page(created)}
        self.assertEqual(self._scenario("callErrors", pages), "ok")

    def test_hydration_keeps_the_servers_number_text_in_blocks(self) -> None:
        """Python writes 2.0 and 2**60 + 1 as the server rendered them; JSON gives the browser 2 and a rounded float,
        which blocks.js wrote over the server's text on load. It keeps the server's text now (lyn.keepServerText
        stays off: only text that differs in how a number is written is kept): in a list, in a condition, in mixed
        text that the server wrote as one text node (split into one node per value), and in a text binding, which
        lyn.js writes only when its value changes, not on an update of other state."""
        _, app = self._app(NUMBERS_PAGE)
        page = call(app, "GET", "/", {"accept": "text/html"})
        self.assertEqual(page.status, 200, page.body_string)
        self.assertIn("<li>2.0</li><li>1152921504606846977</li><li>-0.5</li>", page.body_string)
        self.assertIn("<p><b>2.0</b> <u>1152921504606846977</u></p>", page.body_string)
        # Mixed text in a block is one text node in the page; a text binding has its own
        self.assertIn('<p id="mixed">2.0 1152921504606846977</p>', page.body_string)
        self.assertIn('<p id="twice">00</p>', page.body_string)
        self.assertIn('<p id="bound"><!--pe:t:0-->2.0<!--/pe:t:0--></p>', page.body_string)
        self.assertEqual(self._scenario("numbers", {"/": self._page(page)}), "ok")

    def test_one_island_that_throws_does_not_stop_the_others(self) -> None:
        _, app = self._app(ISOLATION_PAGE)
        page = call(app, "GET", "/", {"accept": "text/html"})
        self.assertEqual(page.status, 200, page.body_string)
        body = page.body_string
        # Bad's state as a page cached before a change might have it: its first render in the browser throws
        start = body.index('data-pe-comp="Bad"')
        state_at = body.index('{"state": {"items": [{"name": "server"}]}', start)
        body = body[:state_at] + '{"state": {"items": [5]}' + body[state_at + len('{"state": {"items": [{"name": "server"}]}'):]
        self.assertEqual(self._scenario("isolation", {"/": {**self._page(page), "body": body}}), "ok")

    # Pages as the framework writes them for SPA navigation (<lyn-slot>, lyn-layouts, lyn-version, each island's state
    # script right after it), with the components' code in three scripts, as while debugging. The component code has the shape the compiler gives it (see
    # test_call_error_data_and_code_slots_compile: __lyn.guard("Name", () => { __lyn.register("Name", {...}); })).
    _HTML = {"status": 200, "headers": {"Content-Type": "text/html; charset=utf-8"}}
    _NAV = ('<script data-lyn-runtime src="/_lyn/assets/lyn.js"></script>'
            '<script data-lyn-runtime src="/_lyn/assets/nav.js"></script>')

    @staticmethod
    def _nav_page(head: str, runtime: str, islands: str, scripts: str) -> str:
        return ('<!DOCTYPE html><html><head><meta name="lyn-navigation" content="spa"><meta name="lyn-layouts" content="">'
                f'<meta name="lyn-version" content="1">{head}<title>T</title></head>'
                '<body><a href="/">Home</a> <a href="/eval">Eval</a> <a href="/browser">Browser</a>'
                f'<lyn-slot data-pe-slot="">{islands}</lyn-slot>{runtime}{scripts}</body></html>')

    @staticmethod
    def _three(suffix: str, broken: str) -> tuple[str, str]:
        """Islands First, Broken and Third (names ending in suffix), each a counter button; Broken's script is broken."""
        islands = scripts = ""
        for i, name in enumerate(["First", "Broken", "Third"]):
            comp, pe_id = name + suffix, f"i{i + 1}"
            islands += (f'<div data-pe-id="{pe_id}" data-pe-comp="{comp}"><button data-pe-e="0">0</button></div>'
                        f'<script type="application/json" data-pe-state="{pe_id}">{{"state": {{"n": 0}}, "props": {{}}}}</script>')
            code = broken if name == "Broken" else (
                f'__lyn.guard("{comp}", () => {{ __lyn.register("{comp}", '
                '{ events: [{ el: 0, event: "click", fn: (s) => { s.n++; } }], texts: {} }); });')
            scripts += f"<script data-lyn-components>{code}</script>"
        return islands, scripts

    def test_one_broken_component_script_does_not_stop_the_others_after_navigation(self) -> None:
        """nav.js runs each component script of the new page on its own, as a browser does on a first load: one that
        throws (here, one that doesn't parse) is reported once as "<Name> navigating", and the islands after it still
        get their code. Through lyn.evalScript, and through an added <script> (the window's error event)."""
        syntax_error = lambda s: f'__lyn.guard("Broken{s}", () => {{ __lyn.register("Broken{s}", {{ ) }});'  # noqa: E731
        pages = {
            "/": {**self._HTML, "body": self._nav_page("", self._NAV, "<p>home</p>", "")},
            "/eval": {**self._HTML, "body": self._nav_page("", self._NAV, *self._three("E", syntax_error("E")))},
            "/browser": {**self._HTML, "body": self._nav_page("", self._NAV, *self._three("B", syntax_error("B")))},
        }
        self.assertEqual(self._scenario("brokenScripts", pages), "ok")

    def test_one_broken_component_script_does_not_stop_the_others_after_a_hot_reload(self) -> None:
        hmr = '<meta name="lyn-hmr" content="/_lyn/hmr">'
        runtime = self._NAV + '<script data-lyn-runtime src="/_lyn/assets/hmr.js"></script>'
        throws = 'window.__brokenRuns = (window.__brokenRuns || 0) + 1; throw new Error("broken");'
        pages = {
            "/": {**self._HTML, "body": self._nav_page(hmr, runtime, *self._three("H", "/* fine for now */"))},
            "edited": {**self._HTML, "body": self._nav_page(hmr, runtime, *self._three("Hot", throws))},
            "/_lyn/hmr": {"status": 200, "headers": {"Content-Type": "application/json"}, "body": '{"code":"a","css":"a"}'},
        }
        self.assertEqual(self._scenario("brokenScriptsHot", pages), "ok")

    def test_spa_navigation_brings_the_runtime_modules_the_new_page_needs(self) -> None:
        """Page A's island needs no runtime module; page B's needs blocks.js (a condition) and call.js. lyn-python
        writes the modules a page uses into its components script (BrowserRuntime.scripts_for, INLINE_MODULES), and
        its only <script src> files are lyn.js, nav.js and hmr.js, the same on every page of an app. So navigation
        needs no loadScripts(): the new page's modules arrive and run with its components. Rendered by the real
        renderer, navigated A -> B in the fake browser, then B's island is used."""
        root, app = make_app({
            "ui/pages/index.lynpy": (
                'def Index():\n    n = state(0)\n'
                '    return <div><a href="/b">B</a><button id="a" onClick={lambda: (n := n + 1)}>{n}</button></div>\n'),
            "ui/pages/b.lynpy": '''
from lyn.http import Response

@route("/api/ping", method="POST")
def ping():
    return Response.json({"pong": 1})

def B():
    show = state(False)
    data, status, _, _, go, *_ = call("/api/ping", method="POST", lazy=True)
    return <div>
        <button id="t" onClick={lambda: (show := not show)}>t</button>
        {<p id="shown">shown</p> if show else None}
        <button id="go" onClick={lambda: go()}>go</button>
        <p id="st">{status}</p>
    </div>
''',
        })
        self.addCleanup(shutil.rmtree, root, True)
        pages = {path: self._page(call(app, "GET", path, {"accept": "text/html"})) for path in ("/", "/b")}
        pages["/api/ping"] = self._page(call(app, "POST", "/api/ping", {"content-type": "application/json"}, "{}"))
        self.assertEqual(pages["/api/ping"]["status"], 200, pages["/api/ping"]["body"])
        a, b = pages["/"]["body"], pages["/b"]["body"]
        self.assertNotIn('__lyn.extend("blocks"', a)
        self.assertIn('__lyn.extend("blocks"', b)
        self.assertIn('__lyn.extend("call"', b)
        srcs = lambda html: re.findall(r'<script[^>]*\ssrc="([^"]+)"', html)  # noqa: E731
        self.assertEqual(srcs(a), srcs(b), "the same script files on both pages")
        self.assertEqual(self._scenario("spaModules", pages), "ok")

    def test_tag_names_from_data_never_make_a_script_or_base(self) -> None:
        """blocks.js __pe.h: compiled Python names its tags in its source (the parser takes only tag names), but an
        island's blocks given a tag from state never make a <script> (any case, SVG too) or a <base>, nor anything for
        what is not a tag name; each is reported once."""
        island = ('<div data-pe-id="pe-port" data-pe-comp="Port">'
                  '<!--pe:b:0--><p>hi</p><!--/pe:b:0--><!--pe:b:1--><b>before</b><p>hi</p><i>after</i><!--/pe:b:1-->'
                  '<!--pe:b:2--><!--/pe:b:2--><svg><!--pe:b:3--><circle></circle><!--/pe:b:3--></svg></div>'
                  '<script type="application/json" data-pe-state="pe-port">'
                  '{"state": {"tag": "p", "text": "hi", "on": false, "svgTag": "circle"}, "props": {}}</script>')
        runtime = ('<script data-lyn-runtime src="/_lyn/assets/lyn.js"></script>'
                   '<script data-lyn-runtime src="/_lyn/assets/blocks.js"></script>')
        body = f"<!DOCTYPE html><html><head><title>T</title></head><body>{island}{runtime}</body></html>"
        self.assertEqual(self._scenario("tagsFromData", {"/": {**self._HTML, "body": body}}), "ok")


if __name__ == "__main__":
    unittest.main()
