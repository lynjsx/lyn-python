"""Runtime, App, TaskBoard example, RPC, LiveHub SSE, uploads, and DevServer tests."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
import urllib.request

from lyn import App, AppTester, Config, DevServer, Live, Project

TASKBOARD_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "examples", "taskboard"))


class RuntimeAndAppTest(unittest.TestCase):
    def test_taskboard_pages_static_assets_and_zero_js_about(self) -> None:
        tester = AppTester.from_config(TASKBOARD_DIR)

        # Interactive board page
        home = tester.get("/").assert_ok()
        home.assert_see("Python TaskBoard")
        home.assert_see('data-pe-comp="Index"')
        home.assert_see("/_lyn/assets/lyn.js")
        home.assert_see("/_lyn/assets/nav.js")
        home.assert_see("Build Python AST JSX compiler")

        # Static About page has 0 island markers
        about = tester.get("/about").assert_ok()
        about.assert_see("Zero-JS Static Page")
        about.assert_dont_see("data-pe-id")

        # Static CSS & runtime JS assets
        tester.get("/style.css").assert_ok().assert_see("--py:")
        tester.get("/_lyn/assets/lyn.js").assert_ok().assert_see("__lyn")
        tester.get("/_lyn/assets/nav.js").assert_ok().assert_see("nav")
        tester.get("/_lyn/assets/hmr.js").assert_ok().assert_see("hmr")

        # Missing route -> 404
        tester.get("/does-not-exist").assert_status(404)

    def test_taskboard_endpoints_rpc_validation_and_multipart_upload(self) -> None:
        tester = AppTester.from_config(TASKBOARD_DIR)

        # Health endpoint
        tester.get("/api/health").assert_ok().assert_json_path("ok", True).assert_json_path("framework", "lyn-python")

        # Server RPC create_task
        res = tester.rpc("create_task", ["Test RPC from unittest", "high"]).assert_ok()
        res.assert_json_path("ok", True)
        titles = [t["title"] for t in res.json["result"]]
        self.assertIn("Test RPC from unittest", titles)

        # Validation error -> HTTP 422
        bad = tester.rpc("create_task", ["x", "invalid"])
        bad.assert_status(422).assert_json_path("ok", False)

        # Missing X-Lyn-Rpc header -> HTTP 403
        tester.post_json("/_lyn/rpc", {"fn": "list_tasks", "args": []}).assert_status(403)

        # Batch RPC
        batch = tester.post_json(
            "/_lyn/rpc",
            {"batch": [{"fn": "list_tasks", "args": []}]},
            headers={"X-Lyn-Rpc": "1"},
        ).assert_ok()
        self.assertTrue(batch.json["results"][0]["ok"])

        # Multipart file upload
        up = tester.post_multipart(
            "/api/upload",
            files={"file": {"filename": "spec.txt", "content_type": "text/plain", "content": b"hello lynpy"}},
        ).assert_ok()
        up.assert_json_path("ok", True).assert_json_path("filename", "spec.txt").assert_json_path("size", 11)

    def test_auth_rate_limit_dynamic_routes_and_redirect(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "ui", "pages"), exist_ok=True)
            with open(os.path.join(tmp, "ui", "pages", "index.lynpy"), "w", encoding="utf-8") as fh:
                fh.write(
                    """
@auth("admin")
@rate_limit(max=2, per=60)
def secret_op(x: int) -> int:
    return x + 1

def Index():
    val = state(0)
    return <button onClick={lambda: (val := secret_op(val))}>{val}</button>
"""
                )
            with open(os.path.join(tmp, "ui", "pages", "item.lynpy"), "w", encoding="utf-8") as fh:
                fh.write(
                    """
def Item(item_id: int):
    if item_id == 0:
        Page.redirect("/about")
    return <h1>Item #{item_id}</h1>
"""
                )
            with open(os.path.join(tmp, "ui", "pages", "not_found.lynpy"), "w", encoding="utf-8") as fh:
                fh.write("def NotFound():\n    return <h1>Custom 404</h1>\n")

            tester = AppTester.from_config(tmp)
            tester.get("/item/42").assert_ok().assert_see("Item #42")
            redir = tester.get("/item/0").assert_status(302)
            self.assertEqual(redir.header("location"), "/about")
            tester.get("/nope").assert_status(404).assert_see("Custom 404")

            # Unauthenticated -> 401
            tester.rpc("secret_op", [1]).assert_status(401)
            # Wrong role -> 403
            tester.acting_as({"id": 2, "role": "viewer"}).rpc("secret_op", [1]).assert_status(403)
            # Admin -> 200 twice, then 429 rate limited!
            tester.acting_as({"id": 1, "role": "admin"})
            tester.rpc("secret_op", [10]).assert_ok().assert_json_path("result", 11)
            tester.rpc("secret_op", [20]).assert_ok().assert_json_path("result", 21)
            tester.rpc("secret_op", [30]).assert_status(429)

    def test_live_hub_etag_wildcard_and_sse(self) -> None:
        Live.reset()
        Live.channel("tasks", lambda _u=None: True)
        Live.channel("org:*", lambda u, ch: u is not None and ch == f"org:{u['org']}")

        tester = AppTester.from_config(TASKBOARD_DIR)
        Live.notify("tasks", {"hello": 1})
        Live.notify("org:acme", {"secret": True})
        Live.notify("private", {"hidden": True})

        # Unauthenticated sees only tasks
        r1 = tester.get("/_lyn/live?channels=tasks,org:acme,private&since=0").assert_ok()
        self.assertEqual(len(r1.json["events"]), 1)
        self.assertEqual(r1.json["events"][0]["channel"], "tasks")

        # ETag 304 when nothing new since cursor
        cur = r1.json["cursor"]
        r2 = tester.get(f"/_lyn/live?channels=tasks&since={cur}").assert_ok()
        etag = r2.header("etag")
        self.assertIsNotNone(etag)
        tester.get(f"/_lyn/live?channels=tasks&since={cur}", headers={"If-None-Match": etag or ""}).assert_status(304)

        # Authenticated org user sees org:acme
        tester.acting_as({"org": "acme"})
        r3 = tester.get("/_lyn/live?channels=org:acme,org:other&since=0").assert_ok()
        self.assertEqual([e["channel"] for e in r3.json["events"]], ["org:acme"])

        # SSE stream endpoint returns text/event-stream with existing + live pushed event
        def push_later() -> None:
            time.sleep(0.08)
            Live.notify("tasks", {"streamed": True})

        t = threading.Thread(target=push_later, daemon=True)
        t.start()
        sse = tester.get(f"/_lyn/live?channels=tasks&since={cur}&stream=1&timeout=0.25").assert_ok()
        t.join(timeout=2)
        self.assertIn("text/event-stream", sse.header("content-type") or "")
        self.assertIn('"streamed": true', sse.body)

    def test_dev_server_live_http(self) -> None:
        app = App.from_config(TASKBOARD_DIR, hot=True)
        srv = DevServer(app, host="127.0.0.1", port=0, quiet=True)
        srv.start(background=True)
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{srv.port}/api/health", timeout=3) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(data["ok"])
                self.assertEqual(data["framework"], "lyn-python")
            with urllib.request.urlopen(f"http://127.0.0.1:{srv.port}/_lyn/hmr", timeout=3) as resp:
                hmr = json.loads(resp.read().decode("utf-8"))
                self.assertIn("version", hmr)
        finally:
            srv.stop()


if __name__ == "__main__":
    unittest.main()
