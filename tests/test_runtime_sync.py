"""The browser runtime files lyn-python copies from Lyn PHP (blocks.js, call.js, components.js, hmr.js), run in Node
with lyn-python's own lyn.js on pages the framework rendered (tests/js/runtime_sync.js):

- call()'s 7th and 8th values, error_data and code: what a failed response said beyond its message (a 422's
  per-field errors) and the HTTP status of the last response
- hydration keeps the server's text of a number the browser writes another way (2.0, an int past 2^53) in blocks
- one island that throws doesn't stop the others (lyn.guard(), register(), update(), extend())
"""

from __future__ import annotations

import json
import os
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


if __name__ == "__main__":
    unittest.main()
