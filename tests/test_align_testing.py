"""The test helpers: a headless browser, live() events, PUT."""

from __future__ import annotations

import os
import shutil
import tempfile
import unittest

from lyn import App, AppTester, Auth, Config, Live, LiveHub, Project, live_notify

NODE = shutil.which("node")
TODO = '''
from lyn import Response

ITEMS = ["Milk"]

@auth
def add_item(text: str):
    if text == "":
        raise RpcError("Say what to buy", 422)
    ITEMS.append(text)
    live_notify("items")
    return list(ITEMS)

def items():
    return list(ITEMS)

def Index():
    Page.title("Shopping")
    rows = live("items", items())
    draft = state("")
    problem = state("")
    big = state(False)

    def add():
        try:
            add_item(draft)
            draft = ""
            problem = ""
        except Exception as e:
            problem = e.message

    return (
        <main>
            <input name="draft" value={draft} onInput={lambda e: (draft := e.target.value)} />
            <input type="checkbox" id="big" checked={big} onChange={lambda e: (big := e.target.checked)} />
            <button onClick={add}>Add</button>
            <p class="problem">{problem}</p>
            <ul>{[<li key={r}>{r.upper() if big else r}</li> for r in rows]}</ul>
            <a href="/old">Elsewhere</a>
            <form method="post" action="/search"><input name="q" value="" /><button>Search</button></form>
        </main>
    )

@route("/old")
def old():
    return Response.redirect("/hello?from=old")

@route("/search", method="POST")
def search(q: str):
    return Response.html("<h1>Found " + q + "</h1>")

@route("/hello")
def hello(request):
    return Response.html("<html><head><title>Hello</title></head><body>Hi from " + request.query["from"] + "</body></html>")

@route("/thing", methods=["PUT"])
def put_thing(name: str):
    return {"name": name}
'''


class TestingTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(LiveHub.reset)
        self.addCleanup(Auth.reset)
        LiveHub.reset()
        Live.channel("items")
        pages = os.path.join(self.tmp.name, "ui", "pages")
        os.makedirs(pages)
        with open(os.path.join(pages, "index.lynpy"), "w", encoding="utf-8") as fh:
            fh.write(TODO)
        self.http = AppTester(App(Project(Config(root=self.tmp.name))))

    def test_put_json(self) -> None:
        self.http.put_json("/thing", {"name": "x"}).assert_ok().assert_json_path("name", "x")

    def test_live_assertions(self) -> None:
        self.http.acting_as({"id": 1})
        with self.http.assert_live("items") as events:
            self.http.rpc("add_item", ["Tea"]).assert_ok()
        self.assertEqual(len(events), 1)
        with self.http.assert_no_live("items"):
            self.http.rpc("add_item", [""]).assert_status(422)
        with self.http.assert_live("items", {"n": 1}):
            live_notify("items", {"n": 1})
        with self.assertRaisesRegex(AssertionError, "Expected an event"), self.http.assert_live("items"):
            pass
        with self.assertRaisesRegex(AssertionError, "Expected no event"), self.http.assert_no_live("items"):
            live_notify("items")

    def test_a_guarded_channel_is_heard_by_who_may(self) -> None:
        Live.channel("secret", lambda user: bool(user and user["id"] == 1))
        self.http.acting_as({"id": 2})
        with self.http.assert_no_live("secret"):
            live_notify("secret", 1)
        self.http.acting_as({"id": 1})
        with self.http.assert_live("secret", 1):
            live_notify("secret", 1)

    @unittest.skipIf(NODE is None, "node not installed")
    def test_the_browser_runs_the_page(self) -> None:
        with self.http.browser("/") as page:
            page.assert_title("Shopping").assert_see("Milk")
            page.fill("input[name=draft]", "Eggs").click("Add").assert_text(".problem", "Authentication required")
            self.http.acting_as({"id": 1})
            page.click("Add").assert_text(".problem", "").assert_no_errors()
            self.assertEqual(page.find("input[name=draft]").value, "")
            page.live().assert_text("ul", "Eggs")
            page.check("main input#big").assert_see("EGGS").uncheck("#big").assert_dont_see("EGGS")

    @unittest.skipIf(NODE is None, "node not installed")
    def test_the_browser_follows_links_redirects_and_forms(self) -> None:
        with self.http.browser("/") as page:
            page.click("Elsewhere").assert_path("/hello?from=old").assert_see("Hi from old").assert_title("Hello")
            page.visit("/").fill("input[name=q]", "tea & milk").click("Search").assert_see("Found tea & milk")
            self.assertEqual(page.status, 200)

    @unittest.skipIf(NODE is None, "node not installed")
    def test_the_browser_says_what_is_wrong(self) -> None:
        page = self.http.browser("/")
        self.addCleanup(page.close)
        for wrong, said in (
            (lambda: page.click("Nope"), 'No element "Nope"'),
            (lambda: page.find("#nope"), "No element #nope on /"),
            (lambda: page.assert_see("Beer"), "The page says: "),
        ):
            with self.assertRaisesRegex(AssertionError, said):
                wrong()
        page.close()
        with self.assertRaisesRegex(AssertionError, "closed"):
            page.click("Add")


if __name__ == "__main__":
    unittest.main()
