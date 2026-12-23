"""Regression tests for feedback/feedback1.md (security hardening audit). Each test names its finding."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import hmac
import json
import os
import shutil
import smtplib
import socket
import sqlite3
import subprocess
import tempfile
import textwrap
import time
import unittest

from lyn import App, Auth, Config, Db, DevServer, Live, Mail, Project, Service
from lyn.errors import CompileError, LynError
from lyn.http.app import _finite, is_cross_site
from lyn.http.request import PayloadTooLarge, Request
from lyn.http.response import Response
from lyn.http.uploaded_file import UploadedFile
from lyn.runtime.component_context import ComponentContext
from lyn.runtime.raw_html import RawHtml
from lyn.storage import LocalDisk

RUNTIME_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "runtime"))
INDEX = "def Index():\n    return <p>hi</p>\n"


def make_app(files: dict[str, str], **cfg_kw: object) -> tuple[str, App]:
    root = tempfile.mkdtemp()
    for rel, src in files.items():
        path = os.path.join(root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(textwrap.dedent(src))
    try:
        cfg = Config.load_file(root)
        for k, v in cfg_kw.items():
            setattr(cfg, k, v)
        return root, App(Project(cfg))
    except BaseException:  # (for the tests of what doesn't compile)
        shutil.rmtree(root, ignore_errors=True)
        raise


def call(app: App, method: str, path: str, headers: dict[str, str] | None = None, body: bytes | str = b"", ip: str = "127.0.0.1") -> Response:
    return app.handle(Request.build(method=method, path=path, headers=headers or {}, body=body, remote_ip=ip))


def rpc(app: App, fn: str, args: list, extra: dict[str, str] | None = None) -> Response:
    hdrs = {"content-type": "application/json", "x-lyn-rpc": "1", **(extra or {})}
    return call(app, "POST", "/_lyn/rpc", hdrs, json.dumps({"fn": fn, "args": args}))


class Feedback1SecurityTest(unittest.TestCase):
    def setUp(self) -> None:
        Live.reset()
        Service.reset()
        Db.reset()
        Auth._secret = None
        Auth._generated = None
        self._env = {k: os.environ.get(k) for k in ("LYN_APP_SECRET", "APP_KEY", "LYN_ENV", "APP_ENV", "LYN_SPLIT_ROLE", "LYN_SERVICE_SECRET")}
        for k in self._env:
            os.environ.pop(k, None)
        self._dirs: list[str] = []

    def tearDown(self) -> None:
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        Auth._secret = None
        Auth._generated = None
        Service.reset()
        for d in self._dirs:
            shutil.rmtree(d, ignore_errors=True)

    def app(self, files: dict[str, str], **cfg_kw: object) -> App:
        root, app = make_app(files, **cfg_kw)
        self._dirs.append(root)
        return app

    # 1. Studio
    def test_01_studio_only_answers_this_machine(self) -> None:
        app = self.app({"ui/pages/index.lynpy": INDEX}, studio=True)
        ok_hdrs = {"host": "127.0.0.1:8080", "x-lyn-studio": "1"}
        self.assertEqual(call(app, "GET", "/_lyn/studio/api/overview", ok_hdrs).status, 200)
        self.assertEqual(call(app, "GET", "/_lyn/studio/api/overview", ok_hdrs, ip="203.0.113.9").status, 404)
        self.assertEqual(call(app, "GET", "/_lyn/studio/api/overview", {**ok_hdrs, "host": "evil.example:8080"}).status, 404)
        self.assertEqual(call(app, "GET", "/_lyn/studio/api/overview", {**ok_hdrs, "x-forwarded-for": "198.51.100.7"}).status, 404)
        self.assertEqual(call(app, "GET", "/_lyn/studio/api/overview", {**ok_hdrs, "host": "[::1]:8080"}, ip="::1").status, 200)
        self.assertEqual(call(app, "GET", "/_lyn/studio/api/overview", {**ok_hdrs, "host": "app.localhost"}).status, 200)
        # No custom header (what a cross-site form or simple fetch sends): refused.
        self.assertEqual(call(app, "GET", "/_lyn/studio/api/overview", {"host": "localhost"}).status, 403)
        forget = json.dumps({"key": "orders:1"})
        self.assertEqual(call(app, "POST", "/_lyn/studio/api/cache/forget", {"host": "localhost", "content-type": "text/plain"}, forget).status, 403)
        self.assertEqual(call(app, "POST", "/_lyn/studio/api/cache/forget", {**ok_hdrs, "content-type": "text/plain"}, forget).status, 415)
        self.assertEqual(call(app, "POST", "/_lyn/studio/api/cache/forget", {**ok_hdrs, "content-type": "application/json"}, forget).status, 200)
        # A change is a POST
        self.assertEqual(call(app, "GET", "/_lyn/studio/api/cache/forget", ok_hdrs).status, 405)
        page = call(app, "GET", "/_lyn/studio", {"host": "localhost"})
        self.assertEqual(page.status, 200)
        self.assertEqual(page.headers["x-frame-options"], "DENY")

    def test_01_studio_hosts_and_wider_redaction(self) -> None:
        app = self.app({"ui/pages/index.lynpy": INDEX}, studio=True, studio_hosts=["dev.internal"])
        self.assertEqual(call(app, "GET", "/_lyn/studio/api/overview", {"host": "dev.internal:8080", "x-lyn-studio": "1"}).status, 200)
        os.environ["LYN_SMTP_PASS"] = "hunter2"
        try:
            env = call(app, "GET", "/_lyn/studio/api/overview", {"x-lyn-studio": "1"}).body_string
        finally:
            os.environ.pop("LYN_SMTP_PASS")
        self.assertNotIn("hunter2", env)

    # 2. Secrets
    def test_02_no_public_default_secret(self) -> None:
        payload = base64.urlsafe_b64encode(json.dumps({"id": 1, "role": "admin", "_exp": 9_999_999_999}).encode()).rstrip(b"=").decode()
        for known in (b"lyn-dev-secret-change-in-production", b"lyn-dev-storage-secret"):
            forged = payload + "." + hmac.new(known, payload.encode(), hashlib.sha256).hexdigest()
            self.assertIsNone(Auth.decode_session(forged))
        # Random per process, stable within it.
        tok = Auth.encode_session({"id": 1})
        self.assertEqual(Auth.decode_session(tok)["id"], 1)
        os.environ["LYN_ENV"] = "production"
        Auth._generated = None
        with self.assertRaises(LynError):
            Auth.encode_session({"id": 1})

    def test_02_purpose_separated_keys(self) -> None:
        Auth.set_secret("s3cret")
        disk = LocalDisk(root=tempfile.mkdtemp())
        self._dirs.append(disk.root)
        exp = int(time.time()) + 60
        old_style = hmac.new(b"s3cret", f"a.txt:{exp}".encode(), hashlib.sha256).hexdigest()
        self.assertFalse(disk.verify_signed_url("a.txt", exp, old_style))
        url = disk.signed_url("a.txt", expires=60)
        sig = url.split("sig=")[1]
        self.assertTrue(disk.verify_signed_url("a.txt", url.split("expires=")[1].split("&")[0], sig))
        self.assertNotEqual(Auth.derived_key("session"), Auth.derived_key("storage"))
        # A session without an expiry is refused.
        b64 = base64.urlsafe_b64encode(b'{"id":1}').rstrip(b"=").decode()
        sig = hmac.new(Auth.derived_key("session"), b64.encode(), hashlib.sha256).hexdigest()
        self.assertIsNone(Auth.decode_session(f"{b64}.{sig}"))

    # 3. Endpoints: ability and rate limit
    def test_03_endpoint_ability_and_rate_limit(self) -> None:
        app = self.app({"ui/api/admin.lynpy": '''
            @auth("admin")
            @route("/api/admin/wipe", method="POST")
            def wipe():
                return {"wiped": True}

            @rate_limit(max=2, per=60)
            @route("/api/ping", method="GET")
            def ping():
                return {"pong": True}
            '''})
        app.project.config.auth_resolver = lambda r: {"id": 2, "role": "viewer"}
        json_hdrs = {"content-type": "application/json"}
        self.assertEqual(call(app, "POST", "/api/admin/wipe", json_hdrs, b"{}").status, 403)
        app.project.config.auth_resolver = lambda r: {"id": 1, "role": "admin"}
        self.assertEqual(call(app, "POST", "/api/admin/wipe", json_hdrs, b"{}").status, 200)
        app.project.config.auth_resolver = lambda r: None
        self.assertEqual(call(app, "POST", "/api/admin/wipe", json_hdrs, b"{}").status, 401)
        codes = [call(app, "GET", "/api/ping").status for _ in range(3)]
        self.assertEqual(codes, [200, 200, 429])
        self.assertIn("retry-after", call(app, "GET", "/api/ping").headers)

    # 4. Service mesh
    def test_04_service_mesh_signatures(self) -> None:
        app = self.app({"ui/pages/index.lynpy": '''
            @auth("billing")
            @service("billing")
            def refund(order_id: int):
                return {"refunded": order_id}

            def Index():
                msg = state("")
                def go():
                    msg = str(refund(1))
                return <button onClick={go}>{msg}</button>
            '''})
        os.environ["LYN_SPLIT_ROLE"] = "billing"
        # Node without a secret refuses mesh calls; a direct browser call is refused on the service node.
        self.assertEqual(rpc(app, "refund", [7], {"x-lyn-service-sig": "garbage"}).status, 503)
        self.assertEqual(rpc(app, "refund", [7]).status, 403)
        Service.set_secret("mesh")

        def signed(body: dict, secret: str = "mesh") -> Response:
            raw = json.dumps(body).encode()
            return call(app, "POST", "/_lyn/rpc", {"content-type": "application/json", "x-lyn-rpc": "1", "x-lyn-service-sig": Service.sign(raw, secret)}, raw)

        base = {"fn": "refund", "args": [7], "user": {"id": 3, "role": "billing"}, "ts": int(time.time())}
        self.assertEqual(signed({**base, "nonce": "n1"}, "wrong").status, 401)
        res = signed({**base, "nonce": "n1"})
        self.assertEqual(res.status, 200, res.body_string)
        self.assertEqual(json.loads(res.body_string), {"ok": True, "result": {"refunded": 7}})
        self.assertEqual(signed({**base, "nonce": "n1"}).status, 401)  # replay
        self.assertEqual(signed({**base, "nonce": "n2", "ts": int(time.time()) - 600}).status, 401)  # stale
        # The forwarded user is what @auth checks on the node.
        self.assertEqual(signed({**base, "nonce": "n3", "user": {"id": 4, "role": "viewer"}}).status, 403)
        # A caller without a secret can't send unsigned calls.
        Service.register("nosecret", "http://127.0.0.1:9")
        with self.assertRaises(Service.Error):
            Service.call("nosecret", "refund", [1])

    # 5. py.js prototype pollution
    @unittest.skipIf(shutil.which("node") is None, "node not installed")
    def test_05_py_js_has_no_prototype_pollution(self) -> None:
        script = f"""
        global.window = global;
        const src = require('fs').readFileSync({json.dumps(os.path.join(RUNTIME_DIR, 'py.js'))}, 'utf8').replace(/^\\/\\*[\\s\\S]*?\\*\\/\\s*/, '');
        const py = eval(src.trim().replace(/;$/, ''))({{ php: {{}}, global }});
        const d = JSON.parse('{{"a": {{"b": 1}}}}');
        // A key the dict doesn't hold is a KeyError (as in Python), never the object's prototype.
        const missing = [];
        for (const k of ['__proto__', 'constructor']) {{
            try {{ py.setitem(py.getitem(d, k), 'polluted', 1); missing.push('no error'); }}
            catch (e) {{ missing.push(e.name); }}
        }}
        py.setitem(d, '__proto__', {{x: 1}});
        const out = [({{}}).polluted, Object.polluted, ({{}}).x, py.getitem(py.getitem(d, 'a'), 'b'), py.getitem(d, '__proto__').x, py.getitem([1, 2], -1), missing];
        console.log(JSON.stringify(out));
        """
        out = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(json.loads(out), [None, None, None, 1, 1, 2, ["KeyError", "KeyError"]])
        with open(os.path.join(RUNTIME_DIR, "dist", "py.json"), encoding="utf-8") as fh:
            catalog = json.load(fh)
        self.assertIn("hasOwn", catalog["needs"]["getitem"])
        self.assertIn("setOwn", catalog["needs"]["setitem"])

    # 6. SMTP certificate verification
    def test_06_smtp_verifies_certificates(self) -> None:
        seen: dict[str, object] = {}

        class FakeSMTP:
            def __init__(self, *a: object, **k: object) -> None:
                seen["init"] = k.get("context")

            def quit(self) -> None:
                pass

            close = quit

            def starttls(self, context: object = None) -> None:
                seen["starttls"] = context

            def login(self, u: str, p: str) -> None:
                seen["login"] = True

            def send_message(self, m: object) -> None:
                pass

        msg = Mail.Message(to="a@b.c", from_addr="f@b.c", subject="s", text="t")
        orig_smtp, orig_ssl = smtplib.SMTP, smtplib.SMTP_SSL
        smtplib.SMTP = FakeSMTP  # type: ignore[misc]
        smtplib.SMTP_SSL = FakeSMTP  # type: ignore[misc]
        try:
            Mail.SmtpDriver(host="mx.example", username="u", password="p", use_tls=True).deliver(msg)
            import ssl

            self.assertIsInstance(seen["starttls"], ssl.SSLContext)
            self.assertEqual(seen["starttls"].verify_mode, ssl.CERT_REQUIRED)  # type: ignore[union-attr]
            self.assertTrue(seen["starttls"].check_hostname)  # type: ignore[union-attr]
            Mail.SmtpDriver(host="mx.example", username="u", password="p", use_ssl=True).deliver(msg)
            self.assertIsInstance(seen["init"], ssl.SSLContext)
            with self.assertRaises(RuntimeError):
                Mail.SmtpDriver(host="mx.example", username="u", password="p").deliver(msg)
            Mail.SmtpDriver(host="127.0.0.1", username="u", password="p").deliver(msg)  # local relay is fine
        finally:
            smtplib.SMTP, smtplib.SMTP_SSL = orig_smtp, orig_ssl
        self.assertEqual(Mail.address("Eve, <x@evil.com>", "eve@ex.com"), '"Eve, <x@evil.com>" <eve@ex.com>')
        with self.assertRaises(ValueError):
            Mail.address("Eve", "eve@ex.com, x@evil.com")

    # 7. ASGI event loop
    def test_07_asgi_sse_does_not_block_the_event_loop(self) -> None:
        app = self.app({"ui/pages/index.lynpy": INDEX})
        Live.channel("pub", lambda u=None: True)

        async def main() -> float:
            sent: list[dict] = []
            got_body = False

            async def receive() -> dict:
                nonlocal got_body
                if not got_body:
                    got_body = True
                    return {"type": "http.request", "body": b"", "more_body": False}
                await asyncio.sleep(10)
                return {"type": "http.disconnect"}

            async def send(m: dict) -> None:
                sent.append(m)

            scope = {"type": "http", "method": "GET", "path": "/_lyn/live", "query_string": b"channels=pub&stream=1&timeout=1", "headers": []}
            t0 = time.monotonic()
            task = asyncio.ensure_future(app.asgi(scope, receive, send))
            await asyncio.sleep(0.05)
            lat = time.monotonic() - t0
            await task
            self.assertEqual(sent[0]["status"], 200)
            self.assertFalse(sent[-1]["more_body"])
            return lat

        self.assertLess(asyncio.run(main()), 0.5)

    def test_07_asgi_stream_stops_on_disconnect(self) -> None:
        app = self.app({"ui/pages/index.lynpy": INDEX})
        Live.channel("pub", lambda u=None: True)

        async def main() -> float:
            calls = 0

            async def receive() -> dict:
                nonlocal calls
                calls += 1
                if calls == 1:
                    return {"type": "http.request", "body": b"", "more_body": False}
                await asyncio.sleep(0.2)
                return {"type": "http.disconnect"}

            async def send(m: dict) -> None:
                pass

            scope = {"type": "http", "method": "GET", "path": "/_lyn/live", "query_string": b"channels=pub&stream=1&timeout=30", "headers": []}
            t0 = time.monotonic()
            await app.asgi(scope, receive, send)
            return time.monotonic() - t0

        self.assertLess(asyncio.run(main()), 3.0)

    # 8. Live parameters
    def test_08_live_parameters_are_parsed_strictly(self) -> None:
        self.assertEqual(_finite("nan", 25.0, 0.05, 30.0), 25.0)
        self.assertEqual(_finite("inf", 25.0, 0.05, 30.0), 25.0)
        self.assertEqual(_finite("-1", 25.0, 0.05, 30.0), 0.05)
        self.assertEqual(_finite("999", 25.0, 0.05, 30.0), 30.0)
        self.assertEqual(_finite("x", 25.0, 0.05, 30.0), 25.0)
        app = self.app({"ui/pages/index.lynpy": INDEX})
        Live.channel("pub", lambda u=None: True)
        self.assertEqual(call(app, "GET", "/_lyn/live?channels=pub&since=abc").status, 400)
        self.assertEqual(call(app, "GET", "/_lyn/live?channels=pub&since=0").status, 200)

    # 9. CSRF on endpoints
    def test_09_endpoints_refuse_cross_site_form_posts(self) -> None:
        app = self.app({"ui/api/x.lynpy": '''
            @route("/api/save", method="POST")
            def save(name: str = ""):
                return {"saved": name}
            '''})
        form = {"content-type": "application/x-www-form-urlencoded", "host": "app.example"}
        self.assertEqual(call(app, "POST", "/api/save", {**form, "sec-fetch-site": "cross-site"}, b"name=x").status, 403)
        self.assertEqual(call(app, "POST", "/api/save", {**form, "origin": "https://evil.example"}, b"name=x").status, 403)
        self.assertEqual(call(app, "POST", "/api/save", {**form, "origin": "null"}, b"name=x").status, 403)
        self.assertEqual(call(app, "POST", "/api/save", {"content-type": "text/plain; charset=json", "origin": "https://evil.example", "host": "app.example"}, '{"name":"x"}').status, 403)
        self.assertEqual(call(app, "POST", "/api/save", {**form, "sec-fetch-site": "same-origin"}, b"name=x").status, 200)
        self.assertEqual(call(app, "POST", "/api/save", {**form, "origin": "https://app.example"}, b"name=x").status, 200)
        self.assertEqual(call(app, "POST", "/api/save", form, b"name=x").status, 200)  # curl / server-to-server
        # Behind a proxy that rewrites Host, X-Forwarded-Host is the site.
        self.assertFalse(is_cross_site(Request.build(headers={"origin": "https://app.example", "host": "127.0.0.1:8080", "x-forwarded-host": "app.example"})))
        # JSON needs a CORS preflight, so CORS policy (not this check) decides.
        self.assertEqual(call(app, "POST", "/api/save", {"content-type": "application/json", "origin": "https://partner.example", "host": "app.example"}, '{"name":"x"}').status, 200)
        # text/plain with "json" in a parameter is not parsed as JSON.
        self.assertEqual(Request.build(method="POST", headers={"content-type": "text/plain; x=json"}, body='{"a":1}').params, {})

    # 10. RPC keyword arguments
    def test_10_rpc_keyword_arguments_are_declared_and_coerced(self) -> None:
        app = self.app({"ui/pages/index.lynpy": '''
            def save(text: str, *, count: int = 0):
                return {"text": text, "count": count}

            def anything(**extra):
                return extra

            def Index():
                msg = state("")
                def go():
                    msg = str(save("x", count=1)) + str(anything(a=1))
                return <button onClick={go}>{msg}</button>
            '''})
        res = rpc(app, "save", ["x", {"count": "5"}])
        self.assertEqual(json.loads(res.body_string)["result"], {"text": "x", "count": 5})
        self.assertEqual(rpc(app, "save", ["x", {"count": "many"}]).status, 400)
        bad = rpc(app, "save", ["x", {"__class__": 1}])
        self.assertEqual(bad.status, 400)
        self.assertEqual(rpc(app, "save", ["x", "y", "z"]).status, 400)
        self.assertEqual(json.loads(rpc(app, "anything", [{"a": 1}]).body_string)["result"], {"a": 1})
        self.assertEqual(rpc(app, "anything", [{"not an identifier": 1}]).status, 400)

    # 11. Exception text
    def test_11_internal_errors_are_not_sent_to_clients(self) -> None:
        app = self.app({"ui/api/x.lynpy": '''
            @route("/api/boom", method="GET")
            def boom():
                raise RuntimeError("password=hunter2")
            '''})
        res = call(app, "GET", "/api/boom")
        self.assertEqual(res.status, 500)
        self.assertNotIn("hunter2", res.body_string)
        app.project.config.debug = True
        shown = call(app, "GET", "/api/boom").body_string
        self.assertIn('"error": "password=', shown)
        self.assertNotIn("hunter2", shown)  # (masked for the developer too: such a page ends up in a screenshot)

    def test_11_rpc_batch_errors_are_generic(self) -> None:
        app = self.app({"ui/pages/index.lynpy": '''
            def boom():
                raise RuntimeError("password=hunter2")

            def Index():
                msg = state("")
                def go():
                    msg = str(boom())
                return <button onClick={go}>{msg}</button>
            '''})
        body = json.dumps({"batch": [{"fn": "boom", "args": []}, "not-a-dict"]})
        res = call(app, "POST", "/_lyn/rpc", {"content-type": "application/json", "x-lyn-rpc": "1"}, body)
        results = json.loads(res.body_string)["results"]
        self.assertEqual(results[0]["error"], "Internal Server Error")
        self.assertEqual(results[1]["status"], 400)

    # 12. Body size
    def test_12_body_size_is_limited(self) -> None:
        class Endless:
            def read(self, n: int = -1) -> bytes:
                return b"x" * (n if n > 0 else 64 * 1024 * 1024)

        with self.assertRaises(PayloadTooLarge):
            Request.from_wsgi({"REQUEST_METHOD": "POST", "CONTENT_LENGTH": str(64 << 20), "wsgi.input": Endless()})
        with self.assertRaises(PayloadTooLarge):
            Request.from_wsgi({"REQUEST_METHOD": "POST", "wsgi.input_terminated": True, "wsgi.input": Endless()}, max_body_bytes=1024)
        app = self.app({"ui/pages/index.lynpy": INDEX}, max_body_bytes=1024)
        statuses: list[int] = []
        app({"REQUEST_METHOD": "POST", "PATH_INFO": "/x", "CONTENT_LENGTH": "4096", "wsgi.input": Endless()}, lambda s, h: statuses.append(int(s.split()[0])))
        self.assertEqual(statuses, [413])
        # The visitor went away in the middle: half a request is not the request
        for came, status in ((b"amount=1", 400), (b"", 400), (b"amount=100", 404)):
            app({"REQUEST_METHOD": "POST", "PATH_INFO": "/x", "CONTENT_LENGTH": "10", "wsgi.input": io.BytesIO(came)}, lambda s, h: statuses.append(int(s.split()[0])))
            self.assertEqual(statuses[-1], status, came)

        async def asgi_big() -> int:
            sent: list[dict] = []

            async def receive() -> dict:
                return {"type": "http.request", "body": b"x" * 800, "more_body": True}

            async def send(m: dict) -> None:
                sent.append(m)

            await app.asgi({"type": "http", "method": "POST", "path": "/x", "headers": []}, receive, send)
            return sent[0]["status"]

        self.assertEqual(asyncio.run(asgi_big()), 413)

        srv = DevServer(app, port=0, quiet=True)
        srv.start(background=True)
        try:
            s = socket.create_connection(("127.0.0.1", srv.port))
            s.sendall(b"POST /x HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 999999999\r\n\r\n")
            head = s.recv(4096).decode("latin-1")
            s.close()
        finally:
            srv.stop()
        self.assertTrue(head.startswith("HTTP/1.1 413"), head)

    # 13. Header injection
    def test_13_crlf_cannot_split_responses(self) -> None:
        with self.assertRaises(ValueError):
            Response.redirect("/a\r\nSet-Cookie: x=1")
        res = Response.text("ok", headers={"x-test": "a\r\nSet-Cookie: x=1"})
        with self.assertRaises(ValueError):
            res.header_items()
        app = self.app({"ui/pages/go.lynpy": '''
            def Go(to: str):
                Page.redirect("/next?u=" + to)
                return <p/>
            ''', "ui/pages/index.lynpy": INDEX})
        app.use(lambda r, nxt: Response.text("x", headers={"x-bad": "1\r\nInjected: 1"}) if r.path == "/bad" else nxt(r))
        self.assertEqual(call(app, "GET", "/bad").status, 500)
        srv = DevServer(app, port=0, quiet=True)
        srv.start(background=True)
        try:
            s = socket.create_connection(("127.0.0.1", srv.port))
            s.sendall(b"GET /go/x%0d%0aSet-Cookie:%20pwn=1 HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
            time.sleep(0.3)
            raw = s.recv(65536).decode("latin-1")
            s.close()
        finally:
            srv.stop()
        self.assertNotIn("\r\nSet-Cookie: pwn=1", raw)
        self.assertIn(" 500 ", raw.split("\r\n", 1)[0])  # (an address with a line break is never sent on)

    # 14. Mass assignment
    def test_14_mass_assignment(self) -> None:
        conn = Db.connect(":memory:")
        conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT, is_admin INTEGER DEFAULT 0)")

        class Open(Db.Model):
            table_name = "users"

        class User(Db.Model):
            table_name = "users"
            fillable = ("name",)

        class Guarded(Db.Model):
            table_name = "users"
            guarded = ("id", "is_admin")

        with self.assertRaises(Db.Error):
            Open.create({"name": "eve"})
        for attack in ({"name": "eve", "is_admin": 1}, {"name": "eve", " is_admin": 1}, {"name": "eve", "IS_ADMIN": 1}, {"name": "eve", "is_admin;": 1}, {"name": "eve", "id": 99}):
            with self.assertRaises(Db.Error):
                User.create(attack)
            with self.assertRaises(Db.Error):
                Guarded.create(attack)
        with self.assertRaises(Db.Error):
            User.create({"name": "a", "NAME": "b"})
        u = User.create({"name": "ada"})
        self.assertEqual((u["name"], u["is_admin"]), ("ada", 0))
        self.assertEqual(Guarded.update_by_id(u["id"], {"name": "bo"})["name"], "bo")
        with self.assertRaises(Db.Error):
            User.update_by_id(u["id"], {"is_admin": 1})

    # 15. DB-API transactions
    def test_15_native_transactions_are_atomic(self) -> None:
        native = sqlite3.connect(":memory:", check_same_thread=False)
        native.execute("CREATE TABLE t (v INTEGER)")
        native.commit()
        conn = Db.connect(native=native, name="native")
        with self.assertRaises(RuntimeError):
            with conn.transaction():
                conn.execute("INSERT INTO t (v) VALUES (?)", [1])
                with conn.transaction():
                    conn.execute("INSERT INTO t (v) VALUES (?)", [2])
                raise RuntimeError("abort")
        self.assertEqual(native.execute("SELECT COUNT(*) FROM t").fetchone()[0], 0)
        with conn.transaction():
            conn.execute("INSERT INTO t (v) VALUES (?)", [3])
        conn.execute("INSERT INTO t (v) VALUES (?)", [4])
        self.assertEqual(native.execute("SELECT COUNT(*) FROM t").fetchone()[0], 2)

    # 16. Uploads
    def test_16_uploads_check_their_content(self) -> None:
        def up(name: str, ct: str, data: bytes) -> UploadedFile:
            return UploadedFile(field_name="f", filename=name, content_type=ct, content=data)

        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
        self.assertEqual(up("a.png", "image/png", png).validate(allowed_types=["image/*"], extensions=["png"]).detected_type, "image/png")
        for bad in (b"<html><script>alert(1)</script>", b"  <svg onload=alert(1)>", b"\x00\x01garbage"):
            with self.assertRaises(Exception):
                up("a.png", "image/png", bad).validate(allowed_types=["image/*"])
        with self.assertRaises(Exception):
            up("a.txt", "text/plain", b"hi <script>alert(1)</script>").validate(allowed_types=["text/plain"])
        up("a.txt", "text/plain", b"just text").validate(allowed_types=["text/plain"])
        up("a.svg", "image/svg+xml", b"<svg></svg>").validate(allowed_types=["image/svg+xml"])
        self.assertTrue(up("x.html", "image/png", png).safe_name().endswith(".png"))
        self.assertEqual(up("..\\..\\evil.png", "image/png", png).filename, "evil.png")
        self.assertEqual(up(".htaccess", "text/plain", b"").filename, "htaccess")

    # 17. Low
    def test_17_island_json_is_script_safe(self) -> None:
        html = str(ComponentContext.wrap_island("<div></div>", id="i1", component="C", state={"x": "<!--<script></script>& "}, props={}, live={}, has_root_tag=True))
        body = html.split('data-pe-state="i1">', 1)[1].rsplit("</script>", 1)[0]
        for bad in ("<", ">", "&", " "):
            self.assertNotIn(bad, body)
        self.assertEqual(json.loads(body)["state"]["x"], "<!--<script></script>& ")

    def test_17_static_files_skip_dotfiles(self) -> None:
        app = self.app({"ui/pages/index.lynpy": INDEX, "public/.env": "SECRET=1\n", "public/.git/config": "x", "public/.well-known/security.txt": "ok", "public/app.css": "body{}"})
        self.assertEqual(call(app, "GET", "/.env").status, 404)
        self.assertEqual(call(app, "GET", "/.git/config").status, 404)
        self.assertEqual(call(app, "GET", "/.well-known/security.txt").status, 200)
        self.assertEqual(call(app, "GET", "/app.css").status, 200)
        self.assertEqual(call(app, "GET", "/app.css%00").status, 404)
        self.assertEqual(call(app, "GET", "/a\x00b").status, 404)

    def test_17_csrf_cookie(self) -> None:
        app = self.app({"ui/pages/index.lynpy": INDEX})
        first = call(app, "GET", "/")
        cookie = first.headers["set-cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertNotIn("Secure", cookie)
        token = cookie.split("=", 1)[1].split(";", 1)[0]
        again = call(app, "GET", "/", {"cookie": f"_lyn_csrf={token}"})
        self.assertNotIn("set-cookie", again.headers)
        self.assertIn(token, again.body_string)
        tossed = call(app, "GET", "/", {"cookie": "_lyn_csrf=attacker-chosen"})
        self.assertNotIn("attacker-chosen", tossed.body_string)
        self.assertIn("set-cookie", tossed.headers)
        secure = call(app, "GET", "/", {"x-forwarded-proto": "https"})
        self.assertIn("Secure", secure.headers["set-cookie"])

    def test_17_passwords_and_session_cookie(self) -> None:
        stored = Auth.hash_password("pw")
        self.assertEqual(stored.split("$")[1], str(Auth.PASSWORD_ITERATIONS))
        self.assertTrue(Auth.verify_password("pw", stored))
        self.assertFalse(Auth.needs_rehash(stored))
        self.assertTrue(Auth.needs_rehash(Auth.hash_password("pw", iterations=1000)))
        c = Auth.session_cookie("tok")
        for part in ("HttpOnly", "Secure", "SameSite=Lax", "Path=/"):
            self.assertIn(part, c)

    def test_17_dangerous_attributes(self) -> None:
        self.assertEqual(RawHtml.attr("data", "javascript:alert(1)"), ' data="about:blank"')
        with self.assertRaises(LynError):
            RawHtml.attr("srcdoc", "<script>alert(1)</script>")
        self.assertEqual(RawHtml.attr("srcdoc", RawHtml("<b>hi</b>")), ' srcdoc="&lt;b&gt;hi&lt;/b&gt;"')
        with self.assertRaises(CompileError):
            self.app({"ui/pages/index.lynpy": 'def Index():\n    x = "alert(1)"\n    return <div onclick={x}></div>\n'})
        # A string literal is the developer's own markup and stays allowed.
        app = self.app({"ui/pages/index.lynpy": 'def Index():\n    return <div onclick="track()">x</div>\n'})
        self.assertIn('onclick="track()"', call(app, "GET", "/").body_string)
        with open(os.path.join(RUNTIME_DIR, "lyn.js"), encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("HTML_ATTRS = new Set(['srcdoc'])", src)
        self.assertIn("'data', 'codebase'", src)

    def test_17_rate_limit_table_is_bounded(self) -> None:
        from lyn.runtime.server_registry import RateLimiter

        class RL:
            max = 5
            per = 60

        limiter = RateLimiter()
        limiter.MAX_KEYS = 100
        for i in range(500):
            limiter.hit("f", RL, Request.build(remote_ip=f"10.0.{i // 250}.{i % 250}"))
        self.assertLessEqual(len(limiter), 100)

    def test_17_job_ids_are_long(self) -> None:
        from lyn import Queue

        Queue.reset()
        jid = Queue.dispatch("x", {})
        self.assertEqual(len(jid), len("job_") + 32)


if __name__ == "__main__":
    unittest.main()
