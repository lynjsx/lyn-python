"""Regression tests for feedback/hardening-baseline.md (the cross-port hardening baseline). Each test names its item."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from lyn import App, Auth, Cache, Config, Db, Live, Project, Service
from lyn.admin_panel import AdminPanel
from lyn.cache import FileStore
from lyn.errors import LynError, ValidationError
from lyn.http.request import Request
from lyn.http.response import Response
from lyn.queue import QueueManager
from lyn.runtime.helpers import validate
from lyn.runtime.raw_html import RawHtml
from lyn.storage import LocalDisk, S3Disk

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_feedback1_security import INDEX, RUNTIME_DIR, call, make_app, rpc

ENV_KEYS = ("LYN_APP_SECRET", "LYN_ENV", "APP_ENV", "LYN_SPLIT_ROLE", "LYN_SERVICE_SECRET", "LYN_TRUSTED_PROXIES",
            "LYN_ADMIN_PASSWORD", "LYN_ADMIN_PASSWORD_HASH", "LYN_ADMIN_USER", "LYN_ADMIN_EMAIL")
ADMIN_HDRS = {"content-type": "application/json", "x-lyn-admin": "1", "host": "127.0.0.1"}


def set_cookie_value(res: Response, name: str) -> str:
    first = res.headers.get("set-cookie", "").split(";", 1)[0]
    key, _, val = first.partition("=")
    return val if key.strip() == name else ""


class HardeningBaselineTest(unittest.TestCase):
    def setUp(self) -> None:
        Live.reset()
        Service.reset()
        Db.reset()
        Cache.reset()
        Auth.reset()
        AdminPanel.reset_login_limiter()
        Auth._secret = None
        Auth._generated = None
        self._env = {k: os.environ.get(k) for k in ENV_KEYS}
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
        Auth.reset()
        Cache.reset()
        Service.reset()
        Db.reset()
        for d in self._dirs:
            shutil.rmtree(d, ignore_errors=True)

    def app(self, files: dict[str, str], **cfg_kw: object) -> App:
        root, app = make_app(files, **cfg_kw)
        self._dirs.append(root)
        return app

    def tmpdir(self) -> str:
        d = tempfile.mkdtemp()
        self._dirs.append(d)
        return d

    # H-01 Dev tooling: off in production, no cross-site callers, no app-wide CORS, no proxy for the dev console.
    def test_h01_studio_and_dev_tools(self) -> None:
        ok = {"host": "127.0.0.1:8080", "x-lyn-studio": "1"}
        app = self.app({"ui/pages/index.lynpy": INDEX}, studio=True, hot_reload=True)
        self.assertEqual(call(app, "GET", "/_lyn/studio/api/overview", ok).status, 200)
        # A cross-site page, even with a loopback Host (DNS rebinding with a cooperative browser)
        self.assertEqual(call(app, "GET", "/_lyn/studio/api/overview", {**ok, "sec-fetch-site": "cross-site"}).status, 404)
        self.assertEqual(call(app, "GET", "/_lyn/studio/api/overview", {**ok, "origin": "https://evil.example"}).status, 404)
        self.assertEqual(call(app, "GET", "/_lyn/studio/api/overview", {**ok, "origin": "null"}).status, 404)
        self.assertEqual(call(app, "GET", "/_lyn/studio/api/overview", {**ok, "origin": "http://127.0.0.1:8080"}).status, 200)
        # An app-wide CORS middleware never opens Studio to other origins
        app.use(Auth.cors_middleware(origin="*"))
        res = call(app, "GET", "/_lyn/studio/api/overview", ok)
        self.assertEqual(res.status, 200)
        self.assertNotIn("access-control-allow-origin", res.headers)
        self.assertEqual(call(app, "GET", "/", {}).headers.get("access-control-allow-origin"), "*")
        self.assertEqual(call(app, "GET", "/_lyn/hmr", ok).status, 200)

        # Production: Studio, HMR and the dev admin console are off whatever the config says
        os.environ["LYN_ENV"] = "production"
        self.assertEqual(call(app, "GET", "/_lyn/studio/api/overview", ok).status, 404)
        self.assertEqual(call(app, "GET", "/_lyn/hmr", ok).status, 404)
        prod = self.app({"ui/pages/index.lynpy": INDEX}, hot_reload=True)
        prod.hot()
        self.assertIsNone(prod._admin)

    def test_h01_dev_admin_refuses_requests_through_a_proxy(self) -> None:
        app = self.app({"ui/pages/index.lynpy": INDEX}, hot_reload=True)
        hdrs = {"host": "127.0.0.1", "x-lyn-admin": "1"}
        self.assertEqual(call(app, "GET", "/_lyn/admin/api/schema", hdrs).status, 200)
        # A reverse proxy on this machine connects from 127.0.0.1: its headers give it away
        for h in ("x-forwarded-for", "x-real-ip", "forwarded"):
            self.assertEqual(call(app, "GET", "/_lyn/admin/api/schema", {**hdrs, h: "203.0.113.9"}).status, 403, h)

    # H-02 Production never shows exception messages, even with debug on.
    def test_h02_no_exception_details_in_production(self) -> None:
        app = self.app({"ui/api.lynpy": "@route('/api/boom')\ndef boom():\n    raise RuntimeError('password=hunter2')\n"}, debug=True)
        self.assertIn('"error": "password=', call(app, "GET", "/api/boom").body_string)
        os.environ["APP_ENV"] = "production"
        res = call(app, "GET", "/api/boom")
        self.assertEqual(res.status, 500)
        self.assertNotIn("password=", res.body_string)
        self.assertNotIn("hunter2", res.body_string)
        self.assertFalse(app.project.config.debug_enabled())

    # H-03 A short secret is refused in production.
    def test_h03_short_secret_refused_in_production(self) -> None:
        os.environ["LYN_ENV"] = "production"
        Auth.set_secret("too-short")
        with self.assertRaises(LynError):
            Auth.encode_session({"id": 1})
        Auth.set_secret("x" * 32)
        self.assertEqual(Auth.decode_session(Auth.encode_session({"id": 1}))["id"], 1)
        os.environ.pop("LYN_ENV")
        Auth.set_secret("short-is-fine-in-dev")
        self.assertIsNotNone(Auth.encode_session({"id": 1}))

    # H-05 Default security headers, overridable; HSTS on HTTPS in production only.
    def test_h05_default_security_headers(self) -> None:
        app = self.app({"ui/pages/index.lynpy": INDEX, "ui/api.lynpy": (
            "from lyn.http.response import Response\n\n@route('/api/framed')\ndef framed():\n"
            "    return Response.json({}, headers={'x-frame-options': 'DENY'})\n"
        )})
        res = call(app, "GET", "/")
        self.assertEqual(res.headers["x-content-type-options"], "nosniff")
        self.assertEqual(res.headers["x-frame-options"], "SAMEORIGIN")
        self.assertEqual(res.headers["referrer-policy"], "strict-origin-when-cross-origin")
        self.assertEqual(res.headers["cross-origin-opener-policy"], "same-origin")
        self.assertNotIn("strict-transport-security", res.headers)
        self.assertEqual(call(app, "GET", "/nope").headers["x-content-type-options"], "nosniff")
        # A response's own header wins; a config entry set to None is left out
        self.assertEqual(call(app, "GET", "/api/framed").headers["x-frame-options"], "DENY")
        app.project.config.security_headers["cross-origin-opener-policy"] = None
        self.assertNotIn("cross-origin-opener-policy", call(app, "GET", "/").headers)

        os.environ["LYN_ENV"] = "production"
        Auth.set_secret("x" * 32)
        https = app.handle(Request.build(method="GET", path="/", scheme="https"))
        self.assertEqual(https.headers["strict-transport-security"], "max-age=31536000")
        self.assertNotIn("strict-transport-security", call(app, "GET", "/").headers)
        app.project.config.hsts = False
        self.assertNotIn("strict-transport-security", app.handle(Request.build(method="GET", path="/", scheme="https")).headers)

    # H-06 JSON size and depth, form field and multipart part counts.
    def test_h06_request_limits(self) -> None:
        app = self.app({
            "ui/api.lynpy": "@route('/api/echo', method='POST')\ndef echo(request):\n    return {'n': len(request.params)}\n",
            "ui/pages/index.lynpy": "def go(x):\n    return 1\n\ndef Index():\n    def click():\n        go([1])\n"
                                    "    return <button onClick={click}>hi</button>\n",
        }, max_json_bytes=1000)
        big = json.dumps({"fn": "go", "args": ["x" * 2000]})
        res = call(app, "POST", "/_lyn/rpc", {"content-type": "application/json", "x-lyn-rpc": "1"}, big)
        self.assertEqual(res.status, 413)
        deep = '{"fn": "go", "args": [' + "[" * 100 + "]" * 100 + "]}"
        res = call(app, "POST", "/_lyn/rpc", {"content-type": "application/json", "x-lyn-rpc": "1"}, deep)
        self.assertEqual(res.status, 400)
        ok = json.dumps({"fn": "go", "args": [[[[1]]]]})
        self.assertEqual(call(app, "POST", "/_lyn/rpc", {"content-type": "application/json", "x-lyn-rpc": "1"}, ok).status, 200)

        form = "&".join(f"f{i}=1" for i in range(1001))
        res = call(app, "POST", "/api/echo", {"content-type": "application/x-www-form-urlencoded"}, form)
        self.assertEqual(res.status, 413)
        parts = "".join(f'--b\r\nContent-Disposition: form-data; name="f{i}"\r\n\r\n1\r\n' for i in range(1001)) + "--b--\r\n"
        res = call(app, "POST", "/api/echo", {"content-type": "multipart/form-data; boundary=b"}, parts)
        self.assertEqual(res.status, 413)
        parts = "".join(f'--b\r\nContent-Disposition: form-data; name="f{i}"\r\n\r\n1\r\n' for i in range(1000)) + "--b--\r\n"
        res = call(app, "POST", "/api/echo", {"content-type": "multipart/form-data; boundary=b"}, parts)
        self.assertEqual((res.status, json.loads(res.body_string)["n"]), (200, 1000))

    # H-09 Redirect helpers stay on this site unless told otherwise.
    def test_h09_redirects_stay_on_site(self) -> None:
        for bad in ("//evil.example", "/\\evil.example", "https://evil.example/x", "javascript:alert(1)", "/\t/evil.example", " //evil.example",
                    "\x01//evil.example", "\x1f/\\evil.example", "\x02https://evil.example"):
            with self.assertRaises(ValueError, msg=bad):
                Response.redirect(bad)
        self.assertEqual(Response.redirect("/next?a=1").headers["location"], "/next?a=1")
        self.assertEqual(Response.redirect("https://sso.example/", allow_external=True).headers["location"], "https://sso.example/")

        app = self.app({
            "ui/pages/go.lynpy": "@route('/go/:to')\ndef Go(to: str):\n    Page.redirect(to)\n    return <p>x</p>\n",
            "ui/pages/out.lynpy": "def Out():\n    Page.redirect('https://partner.example/', allow_external=True)\n    return <p>x</p>\n",
        })
        self.assertEqual(call(app, "GET", "/go/home").headers.get("location"), "home")
        res = call(app, "GET", "/go/javascript:alert(1)")
        self.assertEqual(res.status, 500)
        self.assertNotIn("location", res.headers)
        self.assertEqual(call(app, "GET", "/out").headers.get("location"), "https://partner.example/")
        # `//host/path` doesn't route as `/path`
        self.assertEqual(call(app, "GET", "//evil.example/out").status, 404)

    # H-10 Static files: no symlink out of public/, no encoded traversal.
    def test_h10_static_files_stay_in_public(self) -> None:
        outside = self.tmpdir()
        with open(os.path.join(outside, "secret.txt"), "w") as fh:
            fh.write("TOP SECRET")
        app = self.app({"public/ok.txt": "fine", "ui/pages/index.lynpy": INDEX})
        pub = app.project.config.public_path
        os.symlink(os.path.join(outside, "secret.txt"), os.path.join(pub, "leak.txt"))
        os.symlink(outside, os.path.join(pub, "dir"))
        self.assertEqual(call(app, "GET", "/ok.txt").status, 200)
        for path in ("/leak.txt", "/dir/secret.txt", "/%2e%2e/secret.txt", "/..%2fsecret.txt", "/..\\secret.txt", "/ok.txt%00"):
            res = call(app, "GET", path)
            self.assertNotIn("TOP SECRET", res.body_string, path)
            self.assertEqual(res.status, 404, path)

    # H-11 Logout ends a session token server-side; each login makes a new one; Secure in production.
    def test_h11_session_revocation_and_cookies(self) -> None:
        Auth.set_secret("y" * 32)
        a, b = Auth.encode_session({"id": 1}), Auth.encode_session({"id": 1})
        self.assertNotEqual(a, b)
        self.assertTrue(Auth.revoke_session(a))
        self.assertIsNone(Auth.decode_session(a))
        self.assertIsNotNone(Auth.decode_session(b))
        self.assertFalse(Auth.revoke_session("forged.token"))

        os.environ["LYN_ADMIN_PASSWORD"] = "pw-123"
        app = self.app({"ui/pages/index.lynpy": INDEX})
        app.admin()
        res = call(app, "POST", "/_lyn/admin/api/login", ADMIN_HDRS, json.dumps({"email": "admin", "password": "pw-123"}))
        self.assertEqual(res.status, 200)
        token = set_cookie_value(res, AdminPanel.COOKIE_NAME)
        cookie = {**ADMIN_HDRS, "cookie": f"{AdminPanel.COOKIE_NAME}={token}"}
        self.assertEqual(call(app, "GET", "/_lyn/admin/api/schema", cookie).status, 200)
        self.assertEqual(call(app, "POST", "/_lyn/admin/api/logout", cookie, "{}").status, 200)
        # The old cookie, replayed after logout, no longer works
        self.assertEqual(call(app, "GET", "/_lyn/admin/api/schema", cookie).status, 401)

        os.environ["LYN_ENV"] = "production"
        res = call(app, "POST", "/_lyn/admin/api/login", ADMIN_HDRS, json.dumps({"email": "admin", "password": "pw-123"}))
        self.assertIn("Secure", res.headers["set-cookie"])
        page = self.app({"ui/pages/index.lynpy": INDEX})
        self.assertIn("Secure", call(page, "GET", "/").headers["set-cookie"])

    # H-12 X-Forwarded-For counts only from a trusted proxy.
    def test_h12_client_ip_from_trusted_proxies(self) -> None:
        req = Request.build(headers={"x-forwarded-for": "6.6.6.6"}, remote_ip="203.0.113.9")
        self.assertEqual(req.client_ip, "203.0.113.9")
        req.trusted_proxies = ["10.0.0.0/8"]
        self.assertEqual(req.client_ip, "203.0.113.9")  # the peer isn't a trusted proxy: header ignored
        req = Request.build(headers={"x-forwarded-for": "6.6.6.6, 198.51.100.7, 10.0.0.2"}, remote_ip="10.0.0.1")
        req.trusted_proxies = ["10.0.0.0/8"]
        self.assertEqual(req.client_ip, "198.51.100.7")  # right to left, the first hop that isn't a proxy
        req = Request.build(headers={"x-forwarded-for": "6.6.6.6, junk, 10.0.0.2"}, remote_ip="10.0.0.1")
        req.trusted_proxies = ["10.0.0.0/8"]
        self.assertEqual(req.client_ip, "10.0.0.1")  # never the made-up entry left of a malformed one
        req = Request.build(headers={"x-real-ip": "198.51.100.8"}, remote_ip="::ffff:10.0.0.1")
        req.trusted_proxies = ["10.0.0.0/8"]
        self.assertEqual(req.client_ip, "198.51.100.8")

        app = self.app({"ui/api.lynpy": "@rate_limit(max=1, per=60)\n@route('/api/ping')\ndef ping():\n    return 1\n"},
                       trusted_proxies=["10.0.0.1"])
        hit = lambda ip: call(app, "GET", "/api/ping", {"x-forwarded-for": ip}, ip="10.0.0.1").status  # noqa: E731
        self.assertEqual([hit("198.51.100.1"), hit("198.51.100.2"), hit("198.51.100.1")], [200, 200, 429])
        # Without the setting, everyone behind the proxy shares its address, and a spoofed header changes nothing
        app.project.config.trusted_proxies = []
        self.assertEqual([hit("198.51.100.3"), hit("198.51.100.4")], [200, 429])

    # H-13 @auth / @rate_limit on pages; a login in one request never leaks into another.
    def test_h13_pages_enforce_auth_and_rate_limit(self) -> None:
        app = self.app({
            "ui/pages/admin.lynpy": "@auth('admin')\ndef Admin():\n    return <p>SECRET</p>\n",
            "ui/pages/limited.lynpy": "@rate_limit(max=1, per=60)\ndef Limited():\n    return <p>ok</p>\n",
        })
        res = call(app, "GET", "/admin")
        self.assertEqual((res.status, res.headers.get("location")), (302, "/login"))
        self.assertEqual(call(app, "GET", "/admin", {"accept": "application/json"}).status, 401)
        app.project.config.auth_resolver = lambda _req: {"id": 2, "role": "viewer"}
        res = call(app, "GET", "/admin")
        self.assertEqual(res.status, 403)
        self.assertNotIn("SECRET", res.body_string)
        app.project.config.auth_resolver = lambda _req: {"id": 1, "role": "admin"}
        self.assertIn("SECRET", call(app, "GET", "/admin").body_string)
        self.assertEqual([call(app, "GET", "/limited").status for _ in range(2)], [200, 429])

    def test_h13_login_in_one_request_does_not_leak_into_others(self) -> None:
        app = self.app({"ui/api.lynpy": "@auth\n@route('/api/me')\ndef me():\n    return {'me': 1}\n"})
        app.admin(authenticate=lambda ident, pw: {"id": 7, "role": "admin"} if pw == "pw" else None)
        res = call(app, "POST", "/_lyn/admin/api/login", ADMIN_HDRS, json.dumps({"email": "boss", "password": "pw"}))
        self.assertEqual(res.status, 200)
        out: dict[str, int] = {}
        t = threading.Thread(target=lambda: out.update(s=call(app, "GET", "/api/me", ip="203.0.113.5").status))
        t.start()
        t.join()
        self.assertEqual(out["s"], 401)
        self.assertEqual(call(app, "GET", "/api/me").status, 401)

        # The current_user_resolver answer is cached per request, never for the whole process
        local = threading.local()
        Auth.configure(current_user_resolver=lambda: getattr(local, "user", None))

        def mw(req: Request, nxt):  # type: ignore[no-untyped-def]
            local.user = {"id": 1} if req.header("x-user") else None
            return nxt(req)

        app.use(mw)
        self.assertEqual(call(app, "GET", "/api/me", {"x-user": "1"}).status, 200)
        self.assertEqual(call(app, "GET", "/api/me").status, 401)

    # H-14 The admin login limiter is bounded and keyed on the trusted client address.
    def test_h14_admin_login_limiter_is_bounded(self) -> None:
        limiter = AdminPanel._login_limiter
        old = limiter.MAX_KEYS
        try:
            type(limiter).MAX_KEYS = 50
            for i in range(500):
                limiter.attempt(f"ip-{i}", 10, 60)
            self.assertLessEqual(len(limiter._buckets), 50)
        finally:
            type(limiter).MAX_KEYS = old
            limiter.reset()

    # H-15 Bounded iteration counts, equal-cost dummy hash, rehash on login.
    def test_h15_password_hashing(self) -> None:
        self.assertFalse(Auth.verify_password("pw", "pbkdf2$999999999999$salt$00"))
        self.assertFalse(Auth.verify_password("pw", "pbkdf2$1$salt$00"))
        self.assertFalse(Auth.verify_password("pw", "pbkdf2$1000$salt$" + "é" * 64))

        db_path = os.path.join(self.tmpdir(), "app.db")
        Db.connect(db_path)
        Db.connection().execute("CREATE TABLE users (id INTEGER PRIMARY KEY, email TEXT, password TEXT, role TEXT)")
        old_hash = Auth.hash_password("pw-ada", iterations=10_000)
        Db.connection().execute("INSERT INTO users (email, password, role) VALUES (?, ?, ?)", ["ada@x.io", old_hash, "admin"])
        AdminPanel._dummy_hash = None
        app = self.app({"ui/pages/index.lynpy": INDEX})
        app.admin(ability="admin")
        res = call(app, "POST", "/_lyn/admin/api/login", ADMIN_HDRS, json.dumps({"email": "nobody@x.io", "password": "x"}))
        self.assertEqual(res.status, 401)
        self.assertFalse(Auth.needs_rehash(AdminPanel._dummy_hash or ""))  # full cost, like a real account
        res = call(app, "POST", "/_lyn/admin/api/login", ADMIN_HDRS, json.dumps({"email": "ada@x.io", "password": "pw-ada"}))
        self.assertEqual(res.status, 200)
        stored = Db.table("users").where("email", "ada@x.io").first()["password"]
        self.assertNotEqual(stored, old_hash)
        self.assertFalse(Auth.needs_rehash(stored))
        self.assertTrue(Auth.verify_password("pw-ada", stored))

    # H-16 Signature checks with odd input say no instead of raising.
    def test_h16_constant_time_checks_never_raise(self) -> None:
        Auth.set_secret("z" * 32)
        disk = LocalDisk(root=self.tmpdir())
        self.assertFalse(disk.verify_signed_url("a.txt", int(time.time()) + 60, "é" * 64))
        self.assertFalse(Service.verify_signature(b"{}", "é" * 64, "secret"))
        self.assertFalse(Auth.verify_csrf("abc", "é"))
        self.assertIsNone(Auth.decode_session("e30." + "é" * 64))
        self.assertIsNone(AdminPanel.decode_session("e30." + "é" * 64))

    # H-18 A mesh signature covers the method and path as well as the body.
    def test_h18_mesh_signature_binds_method_and_path(self) -> None:
        Service.set_secret("m" * 32)
        body = json.dumps({"fn": "x", "args": [], "ts": int(time.time()), "nonce": "n1"}).encode()
        sig = Service.sign(body, "m" * 32, method="POST", path="/other")
        with self.assertRaises(Exception):
            Service.verify_request(body, sig, method="POST", path="/_lyn/rpc")
        sig = Service.sign(body, "m" * 32)
        self.assertEqual(Service.verify_request(body, sig, method="POST", path="/_lyn/rpc")["fn"], "x")

    # H-23 Numeric min / max compare numbers; unknown rules are errors.
    def test_h23_validation_rules(self) -> None:
        with self.assertRaises(ValidationError):
            validate({"age": "100"}, {"age": "integer|max:10"})
        with self.assertRaises(ValidationError):
            validate({"age": "5"}, {"age": "required|int|min:18"})
        self.assertEqual(validate({"age": "21"}, {"age": "integer|min:18|max:99"}), {"age": "21"})
        self.assertEqual(validate({"p": "2.5"}, {"p": "numeric|max:3"}), {"p": "2.5"})
        with self.assertRaises(ValidationError):
            validate({"p": "abc"}, {"p": "numeric"})
        with self.assertRaises(ValidationError):
            validate({"name": "ab"}, {"name": "string|min:3"})
        with self.assertRaises(ValueError):
            validate({"name": "ab"}, {"name": "requird|min:1"})

    # H-25 URL attributes: srcset / ping lists, data: only where an image goes.
    def test_h25_url_attributes(self) -> None:
        self.assertIn('src="data:image/png;base64,AA"', RawHtml.attr("src", "data:image/png;base64,AA"))
        self.assertIn('href="about:blank"', RawHtml.attr("href", "data:image/svg+xml,<svg onload=alert(1)>"))
        self.assertIn('data="about:blank"', RawHtml.attr("data", "data:image/svg+xml,x"))
        self.assertIn('srcset="about:blank"', RawHtml.attr("srcset", "a.png 1x, \x01JaVaScRiPt:alert(1) 2x"))
        self.assertIn('srcset="a.png 1x, data:image/png;base64,AA 2x"', RawHtml.attr("srcset", "a.png 1x, data:image/png;base64,AA 2x"))
        self.assertIn('ping="about:blank"', RawHtml.attr("ping", "/a javascript:x"))
        self.assertIn('background="about:blank"', RawHtml.attr("background", " vbscript:x"))
        self.assertIn('formaction="about:blank"', RawHtml.attr("formaction", "\x01javascript:x"))

    @unittest.skipIf(shutil.which("node") is None, "node not installed")
    def test_h25_runtime_url_attributes_match(self) -> None:
        cases = [
            ["href", "data:image/svg+xml,<svg>"], ["src", "data:image/png;base64,AA"],
            ["srcset", "a.png 1x, javascript:alert(1) 2x"], ["srcset", "a.png 1x, b.png 2x"],
            ["ping", "/a JaVa\tscript:x"], ["formaction", " vbscript:x"], ["href", "/ok"],
        ]
        script = f"""
        global.window = global;
        global.document = {{ readyState: 'loading', addEventListener() {{}}, querySelectorAll() {{ return []; }} }};
        require({json.dumps(os.path.join(RUNTIME_DIR, 'dist', 'lyn.js'))});
        let applyAttr;
        __lyn.extend('t', (i) => {{ applyAttr = i.applyAttr; return {{}}; }});
        const out = {json.dumps(cases)}.map(([name, val]) => {{
          const el = {{ attrs: {{}}, setAttribute(k, v) {{ this.attrs[k] = v; }}, removeAttribute(k) {{ delete this.attrs[k]; }} }};
          applyAttr(el, name, val);
          return el.attrs[name];
        }});
        console.log(JSON.stringify(out));
        """
        out = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)
        server = [RawHtml.safe_url_attr(n, v) for n, v in cases]
        self.assertEqual(out, server)
        self.assertEqual(out, ["about:blank", "data:image/png;base64,AA", "about:blank", "a.png 1x, b.png 2x",
                               "about:blank", "about:blank", "/ok"])

    # H-27 A lone surrogate in page data doesn't turn the page into a 500.
    def test_h27_lone_surrogates_do_not_500(self) -> None:
        app = self.app({"ui/pages/x.lynpy": "@route('/x/:name')\ndef X(name: str):\n    n = state(name)\n"
                        "    def go():\n        n = n + '!'\n    return <button onClick={go}>{n}</button>\n"})
        res = app.handle(Request.build(method="GET", path="/x/\udc80abc"))
        self.assertEqual(res.status, 200)
        self.assertIn("abc", res.body_string)
        self.assertEqual(Response.text("a\udc80b").body_bytes, b"a?b")

    # H-30 Storage keys stay in the root; files the framework writes are private.
    @unittest.skipIf(os.name != "posix", "POSIX file modes")
    def test_h30_storage_paths_and_modes(self) -> None:
        root, outside = self.tmpdir(), self.tmpdir()
        disk = LocalDisk(root=os.path.join(root, "store"))
        disk.put("a/b.txt", b"x")
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(disk.root, "a", "b.txt")).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(disk.root, "a")).st_mode), 0o700)
        os.symlink(outside, os.path.join(disk.root, "out"))
        for key in ("out/x.txt", "../x.txt", "a/\x00.txt"):
            with self.assertRaises(ValueError, msg=key):
                disk.put(key, b"pwn")
        self.assertEqual(os.listdir(outside), [])
        public = LocalDisk(root=os.path.join(root, "pub"), file_mode=0o644, dir_mode=0o755)
        public.put("p.txt", b"x")
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(public.root, "p.txt")).st_mode), 0o644)

        cache = FileStore(os.path.join(root, "cache"))
        cache.put("k", {"v": 1})
        self.assertEqual(stat.S_IMODE(os.stat(cache._file_for("k")).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(root, "cache")).st_mode), 0o700)
        qdir = os.path.join(root, "jobs")
        mgr = QueueManager(qdir)
        with mgr._guard:
            mgr._persist({"id": "job_1", "name": "x"})
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(qdir, "job_1.json")).st_mode), 0o600)

    # H-31 S3 keys can't climb out of the bucket path.
    def test_h31_s3_keys_have_no_dot_segments(self) -> None:
        s3 = S3Disk(bucket="b", access_key="AK", secret_key="SK", region="us-east-1", endpoint="https://s3.example/b")
        for key in ("../other/x", "a/./b", "a/../../x", "a\x00b"):
            with self.assertRaises(ValueError, msg=key):
                s3.signed_url(key)
        url = s3.signed_url("a b/c?d#e")
        self.assertTrue(url.startswith("https://s3.example/b/a%20b/c%3Fd%23e?"))


if __name__ == "__main__":
    unittest.main()
