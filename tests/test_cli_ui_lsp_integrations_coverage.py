"""Comprehensive coverage tests for lyn.cli, lyn.ui, lyn.lsp, lyn.studio, and lyn.integrations."""

from __future__ import annotations

import base64
import io
import json
import os
import signal
import sys
import tempfile
import time
import unittest
import urllib.error
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from lyn import App, Config, Project, Queue, Request, Schedule
from lyn.cli import Cli, main as cli_main
from lyn.errors import LynError
from lyn.integrations.asgi import AsgiApp
from lyn.integrations.django import DjangoAdapter
from lyn.integrations.flask import init_flask
from lyn.integrations.wsgi import wsgi_app
from lyn.lsp.server import LspServer
from lyn.studio import RequestProfiler, Studio
from lyn.ui.kit import MAX_BUNDLE_BYTES, UiError, UiKit
from lyn.ui.registry import MAX_RESPONSE_BYTES, RemoteRegistry, _SameHostRedirects
from lyn.ui import studio as ui_studio


class CliCoverageTest(unittest.TestCase):
    def setUp(self) -> None:
        Queue.reset()
        Schedule.reset()
        self._saved_split = os.environ.get("LYN_SPLIT_ROLE")

    def tearDown(self) -> None:
        Queue.reset()
        Schedule.reset()
        if self._saved_split is None:
            os.environ.pop("LYN_SPLIT_ROLE", None)
        else:
            os.environ["LYN_SPLIT_ROLE"] = self._saved_split

    def test_cli_commands_and_error_paths(self) -> None:
        with patch("sys.stdout", new_callable=io.StringIO), patch("sys.stderr", new_callable=io.StringIO):
            self.assertEqual(Cli.run(["version"]), 0)
            self.assertEqual(Cli.run(["help"]), 0)
            self.assertEqual(Cli.run(["no-such-cmd"]), 1)
            self.assertEqual(Cli.run(["new"]), 1)
            self.assertEqual(Cli.run(["compile"]), 1)
            self.assertEqual(Cli.run(["ui:add"]), 1)
            self.assertEqual(Cli.run(["ui:export"]), 1)
            self.assertEqual(Cli.run(["ui:install"]), 1)

            with tempfile.TemporaryDirectory() as tmp:
                app_dir = os.path.join(tmp, "demo")
                self.assertEqual(Cli.run(["new", app_dir]), 0)
                # Add an endpoint so `list` prints pages, endpoints, rpcs, components
                with open(os.path.join(app_dir, "ui", "api.lynpy"), "w", encoding="utf-8") as fh:
                    fh.write('@route("/api/ping", methods=["GET"])\ndef ping():\n    return {"ok": True}\n')

                self.assertEqual(Cli.run(["check", app_dir]), 0)
                self.assertEqual(Cli.run(["list", app_dir]), 0)

                # serve with --port <val> (space-separated option) and --split=billing
                with patch("lyn.cli.DevServer.start") as mstart:
                    self.assertEqual(Cli.run(["serve", app_dir, "--port", "9091", "--split=billing"]), 0)
                    mstart.assert_called_once()
                    self.assertEqual(os.environ.get("LYN_SPLIT_ROLE"), "billing")

                # queue:work --once, and the continuous loop until SIGTERM
                self.assertEqual(Cli.run(["queue:work", app_dir, "--once"]), 0)
                with patch("lyn.queue.time.sleep", side_effect=lambda _s: signal.raise_signal(signal.SIGTERM)):
                    self.assertEqual(Cli.run(["queue:work", app_dir]), 0)

                # schedule:run
                self.assertEqual(Cli.run(["schedule:run", app_dir]), 0)

                # lsp
                with patch("lyn.cli.LspServer") as mlsp_cls:
                    self.assertEqual(Cli.run(["lsp"]), 0)
                    mlsp_cls.return_value.run.assert_called_once()

                # ui:export with metadata flags
                comp_path = os.path.join(app_dir, "ui", "badge.lynpy")
                with open(comp_path, "w", encoding="utf-8") as fh:
                    fh.write("def Badge(text: str):\n    return <span>{text}</span>\n")
                out_bundle = os.path.join(tmp, "Badge.lyn-ui.json")
                self.assertEqual(
                    Cli.run(
                        [
                            "ui:export",
                            comp_path,
                            f"--out={out_bundle}",
                            "--version=2.0.0",
                            "--author=Tester",
                            "--description=A badge",
                            "--tags=ui,badge",
                        ]
                    ),
                    0,
                )
                self.assertTrue(os.path.isfile(out_bundle))

                # Broken .lynpy file -> check in text, json, and github formats
                with open(os.path.join(app_dir, "ui", "broken.lynpy"), "w", encoding="utf-8") as fh:
                    fh.write("def Broken():\n    return <div></span>\n")
                self.assertEqual(Cli.run(["check", app_dir]), 1)
                self.assertEqual(Cli.run(["check", app_dir, "--format=json"]), 1)
                self.assertEqual(Cli.run(["check", app_dir, "--format=github"]), 1)

            # main() raises SystemExit(0)
            with patch.object(sys, "argv", ["lynpy", "--version"]):
                with self.assertRaises(SystemExit) as ctx:
                    cli_main()
                self.assertEqual(ctx.exception.code, 0)


class UiRegistryKitStudioCoverageTest(unittest.TestCase):
    def tearDown(self) -> None:
        RemoteRegistry.reset()

    def test_ui_kit_error_edges(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(UiError):
                UiKit.export(os.path.join(tmp, "missing.lynpy"))
            txt = os.path.join(tmp, "plain.txt")
            with open(txt, "w", encoding="utf-8") as fh:
                fh.write("hello")
            with self.assertRaises(UiError):
                UiKit.export(txt)
            no_comp = os.path.join(tmp, "helper.lynpy")
            with open(no_comp, "w", encoding="utf-8") as fh:
                fh.write("def helper():\n    return 1\n")
            with self.assertRaises(UiError):
                UiKit.export(no_comp)

            # Oversized bundle file
            big_bundle = os.path.join(tmp, "big.lyn-ui.json")
            with open(big_bundle, "wb") as fh:
                fh.write(b" " * (MAX_BUNDLE_BYTES + 1))
            with self.assertRaises(UiError):
                UiKit.install(big_bundle, tmp)

            with self.assertRaises(UiError):
                UiKit.sanitize_name("123invalid")

    def test_remote_registry_edges_and_http_fetch(self) -> None:
        sha = "a" * 40

        redir = _SameHostRedirects()
        req = urllib.request.Request("https://secure.test/repos/o/r/commits/main")
        for elsewhere in (
            "http://secure.test/o/r/x", "https://other.test/o/r/x", "https://secure.test:8443/o/r/x",
            "https://secure.test/repos/evil/r/commits/main", "https://secure.test/repositories/7/commits/main",
        ):
            with self.assertRaises(urllib.error.HTTPError):
                redir.redirect_request(req, None, 302, "Found", {}, elsewhere)
        with patch("urllib.request.HTTPRedirectHandler.redirect_request", return_value="ok") as msup:
            self.assertEqual(redir.redirect_request(req, None, 302, "Found", {}, "https://secure.test/repos/O/r/commits/v2"), "ok")
            msup.assert_called_once()

        with tempfile.TemporaryDirectory() as tmp:
            # Corrupt cache file ignored; corrupt registry.json falls back to tree API
            # Tree API: 404 -> empty; 500 -> UiError; invalid JSON -> empty; flat + standalone + missing component folder
            def fetcher_404(url: str) -> dict:
                if "/commits/" in url:
                    return {"status": 200, "body": json.dumps({"sha": sha})}
                if url.endswith("registry.json"):
                    return {"status": 200, "body": "{bad json"}
                return {"status": 404, "body": ""}

            RemoteRegistry.set_fetcher(fetcher_404)
            cache_dir = os.path.join(tmp, "cache")
            os.makedirs(cache_dir, exist_ok=True)
            # Pre-populate corrupt cache file for owner/repo@main
            import hashlib
            cf = os.path.join(cache_dir, "remote-ui-" + hashlib.sha256(b"owner/repo@main").hexdigest() + ".json")
            with open(cf, "w", encoding="utf-8") as fh:
                fh.write("{corrupt")
            res_empty = RemoteRegistry.list("owner/repo", "main", cache_dir=cache_dir)
            self.assertTrue(res_empty["empty"])

            # _store OSError swallowed
            with patch("builtins.open", side_effect=OSError("ro")):
                RemoteRegistry._store(cf, {"ok": True})

            # Tree API 500 -> UiError
            RemoteRegistry.set_fetcher(
                lambda url: {"status": 200, "body": json.dumps({"sha": sha})}
                if "/commits/" in url
                else ({"status": 404, "body": ""} if "registry.json" in url else {"status": 500, "body": "err"})
            )
            with self.assertRaises(UiError):
                RemoteRegistry.list("owner/repo", "main", refresh=True)

            # Tree API invalid JSON -> empty
            RemoteRegistry.set_fetcher(
                lambda url: {"status": 200, "body": json.dumps({"sha": sha})}
                if "/commits/" in url
                else ({"status": 404, "body": ""} if "registry.json" in url else {"status": 200, "body": "{bad"})
            )
            self.assertTrue(RemoteRegistry.list("owner/repo", "main", refresh=True)["empty"])

            # _registry_item invalid entry + _tree_items flat, standalone, and empty folder
            self.assertIsNone(RemoteRegistry._registry_item("not-a-dict", "o/r", sha))
            tree_items = RemoteRegistry._tree_items(
                [
                    "FlatComp/component/FlatComp.lynpy",
                    "FlatComp/docs/README.md",
                    "OnlyDocs/docs/README.md",
                    "extra/Solo.lynpy",
                ],
                "o/r",
                sha,
            )
            names = {i["name"] for i in tree_items}
            self.assertEqual(names, {"FlatComp", "Solo"})

            # preview(): missing commit -> UiError; raw 500 -> contents API base64 fallback; corrupt contents -> UiError; bundle preview
            RemoteRegistry.set_fetcher(lambda _url: {"status": 404, "body": ""})
            with self.assertRaises(UiError):
                RemoteRegistry.preview("Foo.lynpy", "o/r", "missing-branch")

            # Raw 500 -> contents API success
            src_code = "def Card():\n    return <div/>\n"
            b64_src = base64.b64encode(src_code.encode()).decode("ascii")
            RemoteRegistry.set_fetcher(
                lambda url: {"status": 500, "body": "err"}
                if "raw.githubusercontent.com" in url
                else {"status": 200, "body": json.dumps({"content": b64_src})}
            )
            prev = RemoteRegistry.preview("Card.lynpy", "o/r", sha)
            self.assertEqual(prev["source"], src_code)

            # Raw 500 -> contents API bad base64 -> UiError
            RemoteRegistry.set_fetcher(
                lambda url: {"status": 500, "body": "err"}
                if "raw.githubusercontent.com" in url
                else {"status": 200, "body": "{bad"}
            )
            with self.assertRaises(UiError):
                RemoteRegistry.preview("Card.lynpy", "o/r", sha)

            # Preview invalid bundle JSON and valid bundle JSON + install bundle + install errors
            RemoteRegistry.set_fetcher(lambda _url: {"status": 200, "body": "{bad"})
            pb_bad = RemoteRegistry.preview("X.lyn-ui.json", "o/r", sha)
            self.assertEqual(pb_bad["kind"], "bundle")
            self.assertIsNone(pb_bad["bundle"])

            bundle_obj = {
                "schema": "lyn-ui/v1",
                "language": "python",
                "name": "RemoteBadge",
                "source": "def RemoteBadge():\n    return <span/>\n",
            }
            RemoteRegistry.set_fetcher(lambda _url: {"status": 200, "body": json.dumps(bundle_obj)})
            with self.assertRaises(UiError):
                RemoteRegistry.install("README.md", tmp, "o/r", sha)
            with self.assertRaises(UiError):
                RemoteRegistry.install("RemoteBadge.lynpy", tmp, "o/r", "main", commit="not-a-sha")
            dest = os.path.join(tmp, "ui", "components")
            lock_path = os.path.join(tmp, "lyn-ui.lock.json")
            inst = RemoteRegistry.install("RemoteBadge.lyn-ui.json", dest, "o/r", "main", lock_file=lock_path, commit=sha)
            self.assertTrue(os.path.isfile(inst["path"]))

            # Install .lynpy with no components -> UiError
            RemoteRegistry.set_fetcher(lambda _url: {"status": 200, "body": "def helper():\n    return 1\n"})
            with self.assertRaises(UiError):
                RemoteRegistry.install("Helper.lynpy", dest, "o/r", sha, lock_file=lock_path)

            # Lock file write OSError -> UiError
            RemoteRegistry.set_fetcher(lambda _url: {"status": 200, "body": "def Good():\n    return <div/>\n"})
            with self.assertRaises(UiError):
                RemoteRegistry.install("Good.lynpy", dest, "o/r", sha, lock_file=os.path.join(tmp, "no_dir", "sub", "lock.json"))

            # resolve_commit invalid JSON body -> UiError
            RemoteRegistry.set_fetcher(lambda _url: {"status": 200, "body": "{bad"})
            with self.assertRaises(UiError):
                RemoteRegistry.resolve_commit("o/r", "main")

            # project_root fallback to directory itself when no markers exist above (mock isfile=False)
            with patch("os.path.isfile", return_value=False):
                self.assertEqual(RemoteRegistry.project_root(tmp), os.path.abspath(tmp))

            # _base_name fallback
            self.assertEqual(RemoteRegistry._base_name("README.md"), "README.md")

        # Real _fetch path with mocked build_opener & sleep
        RemoteRegistry.set_fetcher(None)
        with patch("lyn.ui.registry.time.sleep"):
            # 200 OK
            fake_resp = MagicMock()
            fake_resp.status = 200
            fake_resp.read.return_value = b"ok-body"
            fake_resp.__enter__.return_value = fake_resp
            opener = MagicMock()
            opener.open.return_value = fake_resp
            with patch("urllib.request.build_opener", return_value=opener):
                self.assertEqual(RemoteRegistry._fetch("https://example.test/x"), {"status": 200, "body": "ok-body"})

            # HTTPError 404
            http_err = urllib.error.HTTPError("https://example.test/x", 404, "Not Found", {}, io.BytesIO(b"missing"))
            opener.open.side_effect = http_err
            with patch("urllib.request.build_opener", return_value=opener):
                self.assertEqual(RemoteRegistry._fetch("https://example.test/x"), {"status": 404, "body": "missing"})

            # 503 retries 3 times then returns last
            r503 = MagicMock()
            r503.status = 503
            r503.read.return_value = b"busy"
            r503.__enter__.return_value = r503
            opener.open.side_effect = None
            opener.open.return_value = r503
            with patch("urllib.request.build_opener", return_value=opener):
                self.assertEqual(RemoteRegistry._fetch("https://example.test/x")["status"], 503)

            # URLError retries 3 times then raises UiError
            opener.open.side_effect = urllib.error.URLError("offline")
            with patch("urllib.request.build_opener", return_value=opener):
                with self.assertRaises(UiError):
                    RemoteRegistry._fetch("https://example.test/x")

            # Oversized response -> UiError
            rbig = MagicMock()
            rbig.status = 200
            rbig.read.return_value = b"x" * (MAX_RESPONSE_BYTES + 1)
            rbig.__enter__.return_value = rbig
            opener.open.side_effect = None
            opener.open.return_value = rbig
            with patch("urllib.request.build_opener", return_value=opener):
                with self.assertRaises(UiError):
                    RemoteRegistry._fetch("https://example.test/x")

    def test_ui_studio_and_studio_edges(self) -> None:
        # builtin_demo_source returning None when demo file missing
        with patch("os.path.isfile", return_value=False):
            self.assertIsNone(ui_studio.builtin_demo_source("Pagination"))

        # render_demo non-200 status -> UiError
        with patch("lyn.http.app.App.handle", return_value=SimpleNamespace(status=500, body_string="boom")):
            with self.assertRaises(UiError):
                ui_studio.render_demo("P", "def P():\n    return <div/>\n", "def Demo():\n    return <P/>\n")

        # store_demo expiration & MAX_DEMOS eviction
        ui_studio._demos.clear()
        ui_studio._demos["stale"] = ("<p>old</p>", 0.0)
        for i in range(ui_studio.MAX_DEMOS + 2):
            ui_studio.store_demo(f"<p>{i}</p>")
        self.assertNotIn("stale", ui_studio._demos)
        self.assertLessEqual(len(ui_studio._demos), ui_studio.MAX_DEMOS)

        # UiStudioApi and Studio edges
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "ui", "pages"), exist_ok=True)
            with open(os.path.join(tmp, "lyn.json"), "w", encoding="utf-8") as fh:
                json.dump({"sources": ["ui"], "pages": "ui/pages"}, fh)
            with open(os.path.join(tmp, "ui", "pages", "index.lynpy"), "w", encoding="utf-8") as fh:
                fh.write("def Index():\n    return <h1>Hi</h1>\n")
            with open(os.path.join(tmp, "ui", "card.lynpy"), "w", encoding="utf-8") as fh:
                fh.write("def Card():\n    return <div/>\n")
            # Corrupt lock file
            with open(os.path.join(tmp, "lyn-ui.lock.json"), "w", encoding="utf-8") as fh:
                fh.write("{corrupt")

            proj = Project(Config.load_file(tmp))
            profiler = RequestProfiler()
            for i in range(RequestProfiler.MAX_ENTRIES + 5):
                profiler.record(method="GET", path=f"/{i}", status=200, duration_ms=1.0)
            self.assertEqual(len(profiler.entries()), RequestProfiler.MAX_ENTRIES)

            studio = Studio(proj, profiler)
            # Invalid remote_ip -> allows False
            self.assertFalse(studio.allows(Request.build(path="/_lyn/studio", remote_ip="not-an-ip")))

            hdr = {"x-lyn-studio": "1", "content-type": "application/json", "host": "127.0.0.1"}
            # Empty channel in /api/live/notify -> 400
            self.assertEqual(
                studio.handle(Request.build(method="POST", path="/_lyn/studio/api/live/notify", headers=hdr, body=b"{}")).status,
                400,
            )
            # Unknown studio endpoint -> 404
            self.assertEqual(
                studio.handle(Request.build(method="GET", path="/_lyn/studio/api/nope", headers=hdr)).status,
                404,
            )
            # Unknown /api/ui/ route -> falls through to Studio 404
            self.assertEqual(
                studio.handle(Request.build(method="GET", path="/_lyn/studio/api/ui/nope", headers=hdr)).status,
                404,
            )

            # UiStudioApi: LynError -> 400; _catalog with corrupt lock & UiError components_dir
            api = studio._ui
            with patch.object(api, "_catalog", side_effect=LynError("lyn boom")):
                self.assertEqual(api.handle(Request.build(method="GET", path="/_lyn/studio/api/ui/catalog"), "/api/ui/catalog").status, 400)  # type: ignore[union-attr]
            with patch.object(UiKit, "components_dir", side_effect=UiError("no dir")):
                cat_res = api._catalog(Request.build(path="/"))
                self.assertEqual(cat_res.status, 200)
                self.assertIn("error", json.loads(cat_res.body_string)["lock"])

            # _export with tags string
            exp_res = api._export(
                Request.build(
                    method="POST",
                    path="/",
                    headers={"content-type": "application/json"},
                    body=json.dumps({"file": "ui/card.lynpy", "tags": "one, two"}).encode(),
                )
            )
            self.assertEqual(exp_res.status, 200)
            self.assertEqual(json.loads(exp_res.body_string)["bundle"]["tags"], ["one", "two"])

            # _install empty bundle -> 400
            self.assertEqual(api._install(Request.build(method="POST", path="/", body=b"{}")).status, 400)

            # _remote with UiError from components_dir
            RemoteRegistry.set_fetcher(lambda _u: {"status": 404, "body": ""})
            with patch.object(UiKit, "components_dir", side_effect=UiError("no dir")):
                self.assertEqual(api._remote(Request.build(path="/?repo=o/r&branch=main")).status, 200)

            # _remote_preview missing file -> 400; _remote_install missing file -> 400
            self.assertEqual(api._remote_preview(Request.build(path="/")).status, 400)
            self.assertEqual(api._remote_install(Request.build(method="POST", path="/", body=b"{}")).status, 400)

            # _demo: builtin missing demo -> 404; remote missing file/demo -> 400; remote missing commit -> 404
            with patch.object(ui_studio, "builtin_demo_source", return_value=None):
                self.assertEqual(
                    api._demo(
                        Request.build(method="POST", path="/", headers={"content-type": "application/json"}, body=json.dumps({"kind": "builtin", "name": "Pagination"}).encode())
                    ).status,
                    404,
                )
            self.assertEqual(
                api._demo(Request.build(method="POST", path="/", headers={"content-type": "application/json"}, body=b'{"kind":"remote"}')).status,
                400,
            )
            self.assertEqual(
                api._demo(
                    Request.build(
                        method="POST",
                        path="/",
                        headers={"content-type": "application/json"},
                        body=json.dumps({"kind": "remote", "repo": "o/r", "branch": "missing", "file": "A.lynpy", "demo": "Demo.lynpy"}).encode(),
                    )
                ).status,
                404,
            )


class LspAndIntegrationsCoverageTest(unittest.TestCase):
    def test_lsp_server_edges(self) -> None:
        # run() breaking on EOF
        out = io.BytesIO()
        srv = LspServer(inp=io.BytesIO(b""), out=out)
        srv.run()

        # initialized, didClose, unknown method with id, unknown notification without id
        self.assertIsNone(srv.handle_message({"method": "initialized"}))
        srv._documents["file:///a.lynpy"] = "def A():\n    return <div/>\n"
        self.assertIsNone(srv.handle_message({"method": "textDocument/didClose", "params": {"textDocument": {"uri": "file:///a.lynpy"}}}))
        self.assertNotIn("file:///a.lynpy", srv._documents)
        self.assertEqual(srv.handle_message({"id": 9, "method": "custom/ping"}), {"jsonrpc": "2.0", "id": 9, "result": None})

        # document_symbols: broken doc -> [], and all 4 function detail categories
        srv._documents["file:///bad.lynpy"] = "def Bad():\n    return <div></span>\n"
        self.assertEqual(srv.document_symbols("file:///bad.lynpy"), [])

        srv._documents["file:///full.lynpy"] = """
@route("/api/x", methods=["GET"])
def ep():
    return 1

def rpc_fn():
    return 2

def pure_helper(a: int):
    return a + 1

def server_helper():
    import os
    return os.getcwd()

def PageComp():
    return <button onClick={lambda: rpc_fn()}>Go</button>
"""
        syms = {s["name"]: s["detail"] for s in srv.document_symbols("file:///full.lynpy")}
        self.assertIn("Endpoint GET /api/x", syms["ep"])
        self.assertEqual(syms["rpc_fn"], "Server Function (RPC)")
        self.assertEqual(syms["pure_helper"], "Helper (compiled to JS)")
        self.assertEqual(syms["server_helper"], "Server Helper")

        # hover_at edge cases: out of range, blank word, unknown word
        self.assertIsNone(srv.hover_at("file:///full.lynpy", 999, 0))
        srv._documents["file:///h.lynpy"] = "   \nunknown_ident\n"
        self.assertIsNone(srv.hover_at("file:///h.lynpy", 0, 1))
        self.assertIsNone(srv.hover_at("file:///h.lynpy", 1, 3))

        # _read_message edge cases: missing Content-Length, empty body, invalid JSON
        self.assertIsNone(LspServer(inp=io.BytesIO(b"X-Other: 1\r\n\r\n"), out=io.BytesIO())._read_message())
        self.assertIsNone(LspServer(inp=io.BytesIO(b"Content-Length: 5\r\n\r\n"), out=io.BytesIO())._read_message())
        self.assertIsNone(LspServer(inp=io.BytesIO(b"Content-Length: 4\r\n\r\n{bad"), out=io.BytesIO())._read_message())

    def test_integrations_django_flask_asgi_wsgi(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "ui", "pages"), exist_ok=True)
            with open(os.path.join(tmp, "ui", "pages", "index.lynpy"), "w", encoding="utf-8") as fh:
                fh.write("def Index():\n    return <h1>OK</h1>\n")
            proj = Project(Config(root=tmp))
            app = App(proj)

            # WSGI with Project
            self.assertIsInstance(wsgi_app(proj), App)

            # ASGI with App & Project
            self.assertIs(AsgiApp(app).lyn_app, app)
            self.assertIs(AsgiApp(proj).lyn_app.project, proj)

            # Flask with App, Project, and add_template_global fallback
            class FakeFlaskWithAdd:
                def __init__(self) -> None:
                    self.wsgi_app = lambda env, sr: [b"host"]
                    self.globals_added: dict = {}

                def add_template_global(self, fn, name: str = "") -> None:
                    self.globals_added[name] = fn

            f1 = FakeFlaskWithAdd()
            self.assertIs(init_flask(f1, app), app)
            self.assertIn("lyn", f1.globals_added)
            f2 = FakeFlaskWithAdd()
            self.assertIs(init_flask(f2, proj).project, proj)

            # Django with App, Project, .headers, META HTTP_* + CONTENT_TYPE + QUERY_STRING, and middleware
            self.assertIs(DjangoAdapter(app).lyn_app, app)
            da = DjangoAdapter(proj)
            self.assertIs(da.lyn_app.project, proj)

            req_hdrs = SimpleNamespace(
                method="GET",
                path="/_lyn/assets/lyn.js",
                headers={"Accept": "*/*"},
                META={"QUERY_STRING": "v=1", "CONTENT_TYPE": "text/plain", "REMOTE_ADDR": "127.0.0.1"},
                body=b"",
                scheme="http",
            )
            st, hdrs, body = da.handle_django_request(req_hdrs)
            self.assertEqual(st, 200)
            self.assertIn(b"__lyn", body)

            req_meta = SimpleNamespace(
                method="GET",
                path="/_lyn/assets/lyn.js",
                META={"HTTP_X_TEST": "1", "CONTENT_TYPE": "text/plain"},
                body=b"",
                scheme="http",
            )
            st2, _, _ = da.handle_django_request(req_meta)
            self.assertEqual(st2, 200)

            class FakeDjangoResp(dict):
                def __init__(self, body: bytes, status: int = 200) -> None:
                    super().__init__()
                    self.body = body
                    self.status = status

            mw = da.middleware(lambda r: ("passthrough", r.path), response_factory=FakeDjangoResp)
            r_lyn = mw(req_hdrs)
            self.assertEqual(r_lyn.status, 200)
            self.assertEqual(mw(SimpleNamespace(path="/normal")), ("passthrough", "/normal"))


if __name__ == "__main__":
    unittest.main()
