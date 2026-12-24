"""CLI, Lyn Studio, LSP 3.17, and WSGI/ASGI/FastAPI/Flask/Django integration tests."""

from __future__ import annotations

import asyncio
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace

from lyn import (
    App,
    AppTester,
    AsgiApp,
    Config,
    Db,
    DjangoAdapter,
    Project,
    WsgiMiddleware,
    init_flask,
    mount_fastapi,
    wsgi_app,
)
from lyn.cli import Cli
from lyn.lsp.server import LspServer

TASKBOARD_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "examples", "taskboard"))


class CliLspStudioIntegrationsTest(unittest.TestCase):
    def test_cli_new_check_list_compile_cache_clear(self) -> None:
        self.addCleanup(Db.reset)  # the app's database: another test would make its folder again
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = os.path.join(tmp, "demo_app")

            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(Cli.run(["new", app_dir]), 0)
            self.assertTrue(os.path.isfile(os.path.join(app_dir, "lyn.json")))
            self.assertTrue(os.path.isfile(os.path.join(app_dir, "ui", "pages", "index.lynpy")))

            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(Cli.run(["check", app_dir, "--format=json"]), 0)
            chk = json.loads(buf.getvalue())
            self.assertTrue(chk["ok"])
            self.assertEqual(chk["files"], 8)  # layout, index, about, register, login, dashboard, the Counter component and api/auth

            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(Cli.run(["list", app_dir, "--json"]), 0)
            listed = json.loads(buf.getvalue())
            self.assertIn("greet_server", listed["rpcs"])

            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(Cli.run(["compile", os.path.join(app_dir, "ui", "pages", "about.lynpy")]), 0)
            self.assertIn("0 bytes", buf.getvalue())

            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(Cli.run(["cache", app_dir]), 0)
            self.assertTrue(os.path.isdir(os.path.join(app_dir, ".lyn-cache", "compiled")))

            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(Cli.run(["clear", app_dir]), 0)
            self.assertFalse(os.path.exists(os.path.join(app_dir, ".lyn-cache")))

    def test_studio_endpoints_and_env_redaction(self) -> None:
        os.environ["LYN_TEST_API_SECRET"] = "top-secret-value"
        os.environ["LYN_PUBLIC_LABEL"] = "visible-value"
        try:
            cfg = Config.load_file(TASKBOARD_DIR)
            cfg.studio = True
            app = App(Project(cfg))
            tester = AppTester(app).with_header("X-Lyn-Studio", "1")

            tester.get("/_lyn/studio").assert_ok().assert_see("Lyn Studio")
            ov = tester.get("/_lyn/studio/api/overview").assert_ok()
            ov.assert_json_path("framework.id", "lyn-python")
            env = {row["key"]: row for row in ov.json["env"]}
            self.assertEqual(env["LYN_PUBLIC_LABEL"]["value"], "visible-value")
            self.assertTrue(env["LYN_TEST_API_SECRET"]["masked"])
            self.assertEqual(env["LYN_TEST_API_SECRET"]["value"], "top-••••••••alue")

            routes = tester.get("/_lyn/studio/api/routes").assert_ok()
            self.assertGreaterEqual(len(routes.json["pages"]), 2)
            self.assertGreaterEqual(len(routes.json["serverFunctions"]), 3)

            tester.get("/_lyn/studio/api/queue").assert_ok()
            self.assertEqual(tester.get("/_lyn/studio/api/diagnostics").assert_ok().json["problems"], [])

            # Hit a normal page so profiler records it
            tester.get("/about").assert_ok()
            prof = tester.get("/_lyn/studio/api/profiler").assert_ok()
            self.assertTrue(any(e["path"] == "/about" for e in prof.json["entries"]))
            tester.post_json("/_lyn/studio/api/profiler/clear", {}).assert_ok()
        finally:
            os.environ.pop("LYN_TEST_API_SECRET", None)
            os.environ.pop("LYN_PUBLIC_LABEL", None)

    def test_lsp_server_framing_diagnostics_symbols_and_hover(self) -> None:
        def frame(obj: dict) -> bytes:
            raw = json.dumps(obj).encode("utf-8")
            return f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii") + raw

        msgs = b"".join(
            [
                frame({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
                frame(
                    {
                        "jsonrpc": "2.0",
                        "method": "textDocument/didOpen",
                        "params": {
                            "textDocument": {
                                "uri": "file:///app/page.lynpy",
                                "text": "def Counter():\n    c = state(0)\n    return <div>{c}</div>\n",
                            }
                        },
                    }
                ),
                frame(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "textDocument/documentSymbol",
                        "params": {"textDocument": {"uri": "file:///app/page.lynpy"}},
                    }
                ),
                frame(
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "textDocument/hover",
                        "params": {"textDocument": {"uri": "file:///app/page.lynpy"}, "position": {"line": 1, "character": 10}},
                    }
                ),
                frame(
                    {
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "textDocument/completion",
                        "params": {"textDocument": {"uri": "file:///app/page.lynpy"}},
                    }
                ),
                frame(
                    {
                        "jsonrpc": "2.0",
                        "method": "textDocument/didChange",
                        "params": {
                            "textDocument": {"uri": "file:///app/page.lynpy"},
                            "contentChanges": [{"text": "def Broken():\n    return <div><span></div>\n"}],
                        },
                    }
                ),
                frame({"jsonrpc": "2.0", "id": 5, "method": "shutdown"}),
                frame({"jsonrpc": "2.0", "method": "exit"}),
            ]
        )

        out = io.BytesIO()
        LspServer(inp=io.BytesIO(msgs), out=out).run()
        out.seek(0)
        responses: list[dict] = []
        while True:
            hdr = out.readline()
            if not hdr:
                break
            length = int(hdr.split(b":", 1)[1].strip())
            out.readline()
            responses.append(json.loads(out.read(length).decode("utf-8")))

        by_id = {r["id"]: r for r in responses if "id" in r}
        self.assertEqual(by_id[1]["result"]["serverInfo"]["name"], "lynpy-lsp")
        self.assertEqual(by_id[2]["result"][0]["name"], "Counter")
        self.assertIn("state(initial)", by_id[3]["result"]["contents"]["value"])
        self.assertGreaterEqual(len(by_id[4]["result"]), 10)

        diags = [r["params"]["diagnostics"] for r in responses if r.get("method") == "textDocument/publishDiagnostics"]
        self.assertEqual(diags[0], [])
        self.assertEqual(len(diags[1]), 1)
        self.assertIn("Mismatched closing tag", diags[1][0]["message"])

    def test_wsgi_asgi_fastapi_flask_django_integrations(self) -> None:
        # 1. WSGI standalone & middleware
        application = wsgi_app(TASKBOARD_DIR)
        captured: dict = {}

        def start_resp(status: str, headers: list) -> None:
            captured["status"] = status
            captured["headers"] = dict(headers)

        body = b"".join(
            application(
                {"REQUEST_METHOD": "GET", "PATH_INFO": "/api/health", "QUERY_STRING": "", "wsgi.input": io.BytesIO(b"")},
                start_resp,
            )
        )
        self.assertTrue(captured["status"].startswith("200"))
        self.assertTrue(json.loads(body.decode("utf-8"))["ok"])

        def host_wsgi(_env: dict, sr) -> list[bytes]:
            sr("200 OK", [("content-type", "text/plain")])
            return [b"from-host"]

        mw = WsgiMiddleware(host_wsgi, application)
        self.assertEqual(b"".join(mw({"REQUEST_METHOD": "GET", "PATH_INFO": "/other", "wsgi.input": io.BytesIO(b"")}, start_resp)), b"from-host")
        asset_bytes = b"".join(mw({"REQUEST_METHOD": "GET", "PATH_INFO": "/_lyn/assets/lyn.js", "wsgi.input": io.BytesIO(b"")}, start_resp))
        self.assertIn(b"__lyn", asset_bytes)

        # 2. ASGI 3.0 & FastAPI mount mock
        asgi = AsgiApp(TASKBOARD_DIR)

        async def run_asgi(app_fn, path: str) -> tuple[int, bytes]:
            sent: list[dict] = []

            async def receive() -> dict:
                return {"type": "http.request", "body": b"", "more_body": False}

            async def send(msg: dict) -> None:
                sent.append(msg)

            await app_fn({"type": "http", "method": "GET", "path": path, "query_string": b"", "headers": []}, receive, send)
            status = sent[0]["status"]
            data = b"".join(m.get("body", b"") for m in sent[1:])
            return status, data

        st, data = asyncio.run(run_asgi(asgi, "/api/health"))
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(data)["framework"], "lyn-python")

        mounted: dict = {}

        class FakeFastAPI:
            def mount(self, path: str, sub_app) -> None:
                mounted[path] = sub_app

        lyn_ui = mount_fastapi(FakeFastAPI(), TASKBOARD_DIR)
        st2, data2 = asyncio.run(run_asgi(mounted["/_lyn"], "/assets/lyn.js"))
        self.assertEqual(st2, 200)
        self.assertIn(b"__lyn", data2)
        self.assertIn("Python TaskBoard", str(lyn_ui.render("Index")))

        # 3. Flask mock
        fake_flask = SimpleNamespace(wsgi_app=host_wsgi, jinja_env=SimpleNamespace(globals={}))
        init_flask(fake_flask, TASKBOARD_DIR)
        rendered_flask = fake_flask.jinja_env.globals["lyn"]("About")
        self.assertIn("Zero-JS Static Page", rendered_flask.__html__())

        # 4. Django adapter
        django = DjangoAdapter(TASKBOARD_DIR)
        self.assertIn("Zero-JS Static Page", django.render_component("About").__html__())
        fake_req = SimpleNamespace(method="GET", path="/_lyn/assets/lyn.js", META={}, headers={}, body=b"")
        status_d, headers_d, body_d = django.handle_django_request(fake_req)
        self.assertEqual(status_d, 200)
        self.assertIn(b"__lyn", body_d)


if __name__ == "__main__":
    unittest.main()
