"""Who counts as the developer at this computer. A tunnel (ngrok, cloudflared) or a reverse proxy connects from 127.0.0.1
for visitors anywhere: they must not get Lyn Studio, hot reload, the Admin Console without a password, or its quick
sign-in."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from typing import Any
from unittest.mock import patch

from lyn import App, Auth, Config, Db, DevServer, Project, Schedule
from lyn._net import host_name, is_local_host, is_local_visitor, is_loopback, remote_header
from lyn.admin_panel import AdminPanel
from lyn.http.app import is_cross_site
from lyn.http.dev_server import _LynHTTPServer
from lyn.http.request import Request
from lyn.http.response import Response
from lyn.integrations.django import DjangoAdapter

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SECRET = "dev-visitor-test-secret-32-bytes-or-more"
VARIABLES = (
    "LYN_ENV", "APP_ENV", "LYN_APP_SECRET", "LYN_ADMIN_PASSWORD", "LYN_ADMIN_PASSWORD_HASH", "LYN_ADMIN_EMAIL",
    "LYN_ADMIN_USER", "LYN_ADMIN_HOSTS", "LYN_STUDIO_HOSTS", "LYN_TRUSTED_PROXIES",
)  # fmt: skip
INDEX = '@route("/mine")\n@auth("admin")\ndef mine():\n    return {"ok": True}\n\ndef Index():\n    return <p>hi</p>\n'
TUNNEL = "abc.example-tunnel.dev"
# What visitors of a tunnel send: its own name, or the Host rewritten to localhost, with each kind of header
REMOTE: dict[str, dict[str, str]] = {
    "its own name": {"host": TUNNEL, "x-forwarded-for": "203.0.113.9", "origin": f"https://{TUNNEL}"},
    "Host rewritten": {"host": "localhost:8080", "x-forwarded-for": "203.0.113.9"},
    "a visitor who says 127.0.0.1": {"x-forwarded-for": "127.0.0.1, 203.0.113.9"},
    "a tunnel in front of a local proxy": {"x-forwarded-for": "203.0.113.9:4000, 127.0.0.1"},
    "IPv6": {"x-forwarded-for": "2001:db8::7"},
    "X-Real-IP": {"x-real-ip": "203.0.113.9"},
    "CF-Connecting-IP": {"host": "127.0.0.1:8080", "cf-connecting-ip": "203.0.113.9"},
    "CF-Connecting-IPv6": {"cf-connecting-ipv6": "2001:db8::7"},
    "True-Client-IP": {"true-client-ip": "203.0.113.9"},
    "X-Client-IP": {"x-client-ip": "203.0.113.9"},
    "X-Cluster-Client-IP": {"x-cluster-client-ip": "203.0.113.9"},
    "Fly-Client-IP": {"fly-client-ip": "203.0.113.9"},
    "Fastly-Client-IP": {"fastly-client-ip": "203.0.113.9"},
    "X-Original-Forwarded-For": {"x-forwarded-for": "127.0.0.1", "x-original-forwarded-for": "203.0.113.9"},
    "a longer name": {"x-forwarded-for": "127.0.0.1", "x-edge-true-client-ip": "203.0.113.9"},
    "one that contradicts another": {"x-forwarded-for": "127.0.0.1", "x-real-ip": "203.0.113.9"},
    "Forwarded": {"forwarded": 'for=127.0.0.1, for="[2001:db8::7]:4711";proto=https'},
    "Forwarded that contradicts the rest": {"x-forwarded-for": "127.0.0.1", "forwarded": "for=203.0.113.9"},
    "Forwarded, a quote left open": {"forwarded": 'for="127.0.0.1:, for="203.0.113.9:4711";host="localhost:8080"'},
    "the same with a bracket": {"forwarded": 'for="[::1], for="[2001:db8::7]:4711"'},
    "the same without quotes of its own": {"forwarded": 'for="127.0.0.1:, for=203.0.113.9'},
    "a quote left open in another part": {"forwarded": 'for=127.0.0.1;by=", for=203.0.113.9'},
    "only a quote left open": {"forwarded": 'for="127.0.0.1'},
    "Forwarded, a second for= without a comma": {"forwarded": "for=127.0.0.1 for=203.0.113.9"},
    "Forwarded, text after the quotes": {"forwarded": 'for="127.0.0.1"x'},
    "Forwarded, an address after the quotes": {"forwarded": 'for="127.0.0.1" 203.0.113.9'},
    "Forwarded, a name it made up": {"forwarded": "for=_hidden"},
    "Forwarded, a for= behind a space": {"x-forwarded-for": "127.0.0.1", "forwarded": "proto=https for=203.0.113.9"},
    "Forwarded, the same behind an address": {"forwarded": "for=127.0.0.1;proto=https for=203.0.113.9"},
    "Forwarded, a for= that isn't in front": {"forwarded": "proto=https;by=127.0.0.1; for=203.0.113.9"},
    "Forwarded, words": {"forwarded": "for=127.0.0.1 evil"},
    "Forwarded, no pairs": {"x-forwarded-for": "127.0.0.1", "forwarded": "127.0.0.1"},
    "Forwarded, no address": {"forwarded": "for="},
    "Forwarded, an empty text": {"forwarded": 'for=""'},
    "Forwarded, another name": {"forwarded": f'for=127.0.0.1;proto=https;Host="{TUNNEL}:443"'},
    "Forwarded, a name that only begins like this computer's": {"forwarded": 'for=127.0.0.1;host="localhost:80@evil.test"'},
    "an open quote": {"x-forwarded-for": '"127.0.0.1'},
    "a quote at its end": {"x-forwarded-for": '127.0.0.1"'},
    "an open quote around a name": {"x-forwarded-for": "127.0.0.1", "x-forwarded-host": '"localhost'},
    "no name at all, in both": {"host": "a@b", "x-forwarded-for": "127.0.0.1", "x-forwarded-host": "c@d"},
    "a header of another proxy": {"x-forwarded-for": "127.0.0.1", "x_envoy.connecting_ip": "203.0.113.9"},
    "more than an address": {"x-forwarded-for": "127.0.0.1:80 203.0.113.9"},
    "an address with a zone": {"x-forwarded-for": "::1%203.0.113.9"},
    "half a bracket": {"x-forwarded-for": "[127.0.0.1"},
    "a port that isn't one": {"x-forwarded-for": "127.0.0.1:x"},
    "digits of another script": {"x-forwarded-for": "127.0.0.1:\u0661"},
    "a short way to write 127.0.0.1": {"x-forwarded-for": "127.1"},
    "an address it hides": {"x-forwarded-for": "unknown"},
    "only the name": {"x-forwarded-host": TUNNEL},
    "only the name, elsewhere": {"x-original-host": TUNNEL},
    "a name behind a local address": {"x-forwarded-for": "127.0.0.1", "x-forwarded-host": TUNNEL},
    "one name of several": {"x-forwarded-for": "127.0.0.1", "x-forwarded-host": f"localhost, {TUNNEL}"},
    "a network far away": {"x-forwarded-for": "127.0.0.1", "cf-ray": "8c1-SIN"},
    "another one": {"x-forwarded-for": "127.0.0.1", "cdn-loop": "cloudflare"},
    "a proxy that doesn't say for whom": {"x-forwarded-proto": "https"},
    "the same, Forwarded": {"forwarded": "proto=https;host=localhost"},
    "the same, Via": {"via": "1.1 edge"},
    "a name with underscores": {"x_real_ip": "203.0.113.9"},
    "a name with dots": {"x.forwarded.for": "203.0.113.9"},
    "a name that hides another": {"x-forwarded-for": "203.0.113.9", "x_forwarded_for": "127.0.0.1"},
}  # fmt: skip
# Read as a whole, none of these is a name of this computer (no browser sends them)
ODD_HOSTS = (
    "localhost:80@evil.test", "[::1].evil.test", "[::1]evil.test", "[::1]:80x", "[127.0.0.1]", "localhost:80evil.test", "localhost:80:80",
    "127.0.0.1:80@evil.test", "user:pw@localhost", "localhost:abc", "localhost/x", "localhost.", ".localhost", "*.localhost", "a b.localhost",
    "localhost\n", "localhost:\u0661",
)  # fmt: skip
LOCAL: dict[str, dict[str, str]] = {
    "localhost": {"host": "localhost:8080", "origin": "http://localhost:8080", "sec-fetch-site": "same-origin"},
    "127.0.0.1": {"host": "127.0.0.1:8080"},
    "[::1]": {"host": "[::1]:8080"},
    "app.localhost": {"host": "app.localhost"},
    "no Host": {"host": ""},
    "behind a local proxy": {
        "host": "localhost:8080", "x-forwarded-for": "127.0.0.1", "x-forwarded-host": "localhost:8080",
        "x-forwarded-proto": "http", "via": "1.1 localhost",
    },
    "Forwarded": {"forwarded": 'for="[::1]:4711";proto=http, For = 127.0.0.1', "x-real-ip": "::1"},
    "Forwarded in every way it may be written": {
        "forwarded": 'ext="a\\"b, for=203.0.113.9";FOR = "127.0.0.\\1" , ,for=[::1]:80;by=203.0.113.9;host="localhost:8080";'
    },
    "quotes in pairs": {"x-forwarded-for": '"127.0.0.1", "[::1]:80"', "x-forwarded-host": '"localhost:8080"'},
    "two local proxies": {"x-forwarded-for": "127.0.0.1:50122, ::ffff:127.0.0.1"},
    "a local proxy that asks for an address": {"host": "127.0.0.1:8080", "x-forwarded-for": "127.0.0.1", "x-forwarded-host": "localhost:9000"},
    "a list with an end missing": {"x-forwarded-for": "127.0.0.1, "},
    "an empty header": {"x-forwarded-for": "", "x-forwarded-host": " "},
}  # fmt: skip
# Every address that answers in development only, and what a visitor elsewhere gets
STUDIO_PATHS = tuple(
    ("GET", f"/_lyn/studio{sub}")
    for sub in ("", "/", "/api/overview", "/api/routes", "/api/graph", "/api/live", "/api/diagnostics", "/api/profiler",
                "/api/db/tables", "/api/db/connections", "/api/queue", "/api/schedules", "/api/mail", "/api/ui/catalog", "/api/unknown")
) + tuple(("POST", f"/_lyn/studio/api/{action}") for action in ("env/reveal", "live/send", "schedules/run", "mail/clear", "profiler/clear", "migrations/run"))  # fmt: skip
ADMIN_PATHS = (
    ("GET", "/_lyn/admin"), ("GET", "/_lyn/admin/login"), ("GET", "/_lyn/admin/api/schema"), ("GET", "/_lyn/admin/api/rbac"),
    ("POST", "/_lyn/admin/api/invoke"), ("POST", "/_lyn/admin/api/login"), ("POST", "/_lyn/admin/api/dev-login"),
)  # fmt: skip


def call(app: App, method: str, path: str, headers: dict[str, str] | None = None, body: Any = None, peer: str = "127.0.0.1") -> Response:
    sent = {"host": "localhost", "x-lyn-studio": "1", "x-lyn-admin": "1", "content-type": "application/json", **(headers or {})}
    raw = b"" if body is None else json.dumps(body).encode("utf-8")
    return app.handle(Request.build(method=method, path=path, headers=sent, body=raw, remote_ip=peer))


def session_of(res: Response) -> str:
    return res.headers["set-cookie"].split(";", 1)[0]


class VisitorCase(unittest.TestCase):
    """Each test starts with no database, secret or LYN_ variables, and leaves none."""

    def setUp(self) -> None:
        kept = {k: os.environ.pop(k, None) for k in VARIABLES}
        self.addCleanup(lambda: [os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v) for k, v in kept.items()])
        self.reset()
        self.addCleanup(self.reset)
        Auth.set_secret(SECRET)
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)
        os.makedirs(os.path.join(self.root, "ui", "pages"))
        with open(os.path.join(self.root, "ui", "pages", "index.lynpy"), "w", encoding="utf-8") as fh:
            fh.write(INDEX)

    @staticmethod
    def reset() -> None:
        Db.reset()
        Auth.reset()
        Schedule.reset()
        AdminPanel.reset_login_limiter()

    def app(self, *, hot: bool = True, **config: Any) -> App:
        cfg = Config.load_file(self.root)
        for key, value in config.items():
            setattr(cfg, key, value)
        app = App(Project(cfg))
        return app.hot() if hot else app

    def users(self) -> None:
        Db.connect(":memory:")
        Db.connection().execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT, email TEXT, password TEXT, role TEXT)")
        Db.table("users").insert({"name": "Root", "email": "root@x.io", "password": "x", "role": "admin"})

    def quick(self, app: App, headers: dict[str, str] | None = None, peer: str = "127.0.0.1") -> Response:
        return call(app, "POST", "/_lyn/admin/api/dev-login", headers, {"id": 1}, peer)

    def schema(self, app: App, headers: dict[str, str] | None = None, cookie: str = "", peer: str = "127.0.0.1") -> int:
        return call(app, "GET", "/_lyn/admin/api/schema", {"cookie": cookie, **(headers or {})}, peer=peer).status


class RuleTest(unittest.TestCase):
    def test_addresses_and_hosts(self) -> None:
        for ip in ("127.0.0.1", "127.8.9.10", "::1", "0:0:0:0:0:0:0:1", "::ffff:127.0.0.1", " 127.0.0.1 ", "localhost"):
            self.assertTrue(is_loopback(ip), ip)
        for ip in ("", None, "128.0.0.1", "10.0.0.1", "0.0.0.0", "::", "::2", "::ffff:10.0.0.1", "2001:db8::1", "127.evil.example",
                   "127.0.0.1.evil.example", "127.1", "2130706433", "0127.0.0.1", "0x7f.0.0.1", "::1%lo0", "127.0.0.1/8", "unknown"):  # fmt: skip
            self.assertFalse(is_loopback(ip), ip)
        for host in ("localhost", "LOCALHOST:8080", "a.localhost", "127.0.0.1:80", "127.0.0.2", "[::1]", "[::1]:80", "::1"):
            self.assertTrue(is_local_host(host), host)
        for host in ("", ":80", "[]", "[::1", "evil.test", "localhost.evil.test", "evillocalhost", "localhost@evil.test", "127.evil.example",
                     "127.0.0.1.evil.example:80", "[::1].evil.test", "[::1]:80:90", "[::1%evil]", "192.168.1.5", "0.0.0.0", "[2001:db8::1]"):  # fmt: skip
            self.assertFalse(is_local_host(host), host)
        for host in ODD_HOSTS:
            self.assertFalse(is_local_host(host), host)
        self.assertEqual([host_name(h) for h in ("Example.com:8080", "[2001:DB8::1]:80", "2001:db8::1", " ", "my_app.test:", "a@b", "http://a")],
                         ["example.com", "2001:db8::1", "2001:db8::1", None, "my_app.test", None, None])  # fmt: skip

    def test_a_visitor_of_a_tunnel_is_not_at_this_computer(self) -> None:
        for case, headers in REMOTE.items():
            with self.subTest(case):
                self.assertIsNotNone(remote_header({"host": "localhost", **headers}))
                self.assertFalse(is_local_visitor(Request.build(headers={"host": "localhost", **headers})))
        for case, headers in LOCAL.items():
            with self.subTest(case):
                self.assertIsNone(remote_header({"host": "localhost", **headers}))
                self.assertTrue(is_local_visitor(Request.build(headers={"host": "localhost", **headers}, remote_ip="::1")))

    def test_headers_never_make_somebody_local(self) -> None:
        for peer in ("192.168.1.20", ""):
            req = Request.build(headers={"x-forwarded-for": "127.0.0.1", "host": "localhost"}, remote_ip=peer)
            self.assertFalse(is_local_visitor(req))
            # `trusted_proxies` says whose X-Forwarded-For names the client for rate limits. Everybody in that range
            # could otherwise say 127.0.0.1
            req.trusted_proxies = ["192.168.0.0/16"]
            self.assertFalse(is_local_visitor(req))

    def test_it_says_which_header_told(self) -> None:
        self.assertEqual(remote_header({"X_Real_IP": "203.0.113.9"}), "x-real-ip: 203.0.113.9")
        self.assertEqual(remote_header({"x-real-ip": "203.0.113.8", "x-forwarded-for": "203.0.113.9"}), "x-forwarded-for: 203.0.113.9")
        self.assertLess(len(remote_header({"x-forwarded-for": "9" * 5000}) or ""), 130)
        # The name the app is known by, passed on by a local proxy
        self.assertIsNone(remote_header({"host": "myapp.test", "x-forwarded-for": "127.0.0.1", "x-forwarded-host": "MyApp.test:443"}))

    def test_a_header_sent_twice_is_one_list(self) -> None:
        for lines in ([b"203.0.113.9", b"127.0.0.1"], [b"127.0.0.1", b"203.0.113.9"]):
            req = Request.from_asgi({"client": ("127.0.0.1", 1), "headers": [(b"X-Forwarded-For", v) for v in lines]}, b"")
            self.assertEqual(req.header("x-forwarded-for"), ", ".join(v.decode() for v in lines))
        split = Request.from_asgi({"client": ("127.0.0.1", 1), "headers": [(b"cookie", b"a=1"), (b"cookie", b"b=2")]}, b"")
        self.assertEqual(split.cookies, {"a": "1", "b": "2"})  # HTTP/2 sends them apart

    def test_an_asgi_server_may_have_taken_the_address_from_a_header(self) -> None:
        """Uvicorn with --forwarded-allow-ips='*' makes the address a visitor made up the one that connected."""
        scope = {"client": ("127.0.0.1", 0), "headers": [(b"host", b"localhost")]}
        self.assertTrue(is_local_visitor(Request.from_asgi(scope, b"")))
        for name, value in ((b"x-forwarded-for", b"127.0.0.1"), (b"forwarded", b"for=127.0.0.1"), (b"x-real-ip", b"127.0.0.1")):
            self.assertFalse(is_local_visitor(Request.from_asgi({**scope, "headers": [*scope["headers"], (name, value)]}, b"")))
        for client in (None, ("", 0), (None, 0)):  # a Unix socket
            self.assertFalse(is_local_visitor(Request.from_asgi({**scope, "client": client}, b"")))

    def test_a_wsgi_server_folds_names_and_may_give_no_address(self) -> None:
        """Under WSGI a visitor's X_Forwarded_For, even an empty one, can have replaced the tunnel's X-Forwarded-For."""
        environ = {"REMOTE_ADDR": "127.0.0.1", "HTTP_HOST": "localhost"}
        self.assertTrue(is_local_visitor(Request.from_wsgi(environ)))
        for value in ("127.0.0.1", "", " "):
            self.assertFalse(is_local_visitor(Request.from_wsgi({**environ, "HTTP_X_FORWARDED_FOR": value})))
        self.assertFalse(is_local_visitor(Request.from_wsgi({**environ, "REMOTE_ADDR": ""})))
        self.assertFalse(is_local_visitor(Request.from_wsgi({**environ, "REMOTE_ADDR": None})))
        self.assertFalse(is_local_visitor(Request.from_wsgi({"HTTP_HOST": "localhost"})))

        class Django:
            method, path = "GET", "/"

            def __init__(self, **meta: str) -> None:
                self.META = meta

        self.assertTrue(is_local_visitor(DjangoAdapter.lyn_request(Django(**environ))))
        self.assertFalse(is_local_visitor(DjangoAdapter.lyn_request(Django(**environ, HTTP_X_REAL_IP="127.0.0.1"))))
        self.assertFalse(is_local_visitor(DjangoAdapter.lyn_request(Django(HTTP_HOST="localhost"))))


class DevelopmentToolsTest(VisitorCase):
    def test_every_address_of_studio_and_hot_reload(self) -> None:
        app = self.app(studio_hosts=[TUNNEL, "myapp.test"])
        for method, path in STUDIO_PATHS:
            with self.subTest(path):
                self.assertNotEqual(call(app, method, path, body={} if method == "POST" else None).body_string, "Not Found")
                for headers in (REMOTE["its own name"], REMOTE["CF-Connecting-IP"], REMOTE["Host rewritten"]):
                    res = call(app, method, path, headers)
                    self.assertEqual((res.status, res.body_string), (404, "Not Found"))
                self.assertEqual(call(app, method, path, peer="192.168.1.20").status, 404)
                self.assertEqual(call(app, method, path, peer="").status, 404)
                self.assertEqual(call(app, method, path, {"host": "127.evil.example"}).status, 404)
        for path in ("/_lyn/studio/api/overview", "/_lyn/hmr"):
            for case, headers in LOCAL.items():
                self.assertEqual(call(app, "GET", path, headers).status, 200, case)
            for case, headers in REMOTE.items():
                with self.subTest(case, path=path):
                    self.assertEqual(call(app, "GET", path, headers).status, 404)
            self.assertEqual(call(app, "GET", path, {"host": "myapp.test", "x-forwarded-for": "::1", "x-forwarded-host": "myapp.test"}).status, 200)
            for host in ("other.test", *ODD_HOSTS):
                self.assertEqual(call(app, "GET", path, {"host": host}).status, 404, host)
        os.environ["LYN_STUDIO_HOSTS"] = f"http://other.test, other.test, {TUNNEL}"  # what the refusal suggests
        self.assertEqual(call(app, "GET", "/_lyn/studio", {"host": "other.test"}).status, 200)
        self.assertEqual(call(app, "GET", "/_lyn/studio", {"host": "http"}).status, 404)
        self.assertEqual(call(app, "GET", "/_lyn/studio", REMOTE["its own name"]).status, 404)
        refused = app._studio.refusal(Request.build(headers={"host": "localhost", "x-real-ip": "203.0.113.9"}))
        self.assertIn("x-real-ip: 203.0.113.9", refused.body_string if refused else "")  # for the log
        # A guard decides on its own
        os.environ["LYN_STUDIO_HOSTS"] = ""
        app.studio(guard=lambda r: True)
        self.assertEqual(call(app, "GET", "/_lyn/studio", REMOTE["its own name"]).status, 200)

    def test_every_address_of_a_console_without_a_sign_in(self) -> None:
        app = self.app()
        for case, headers in LOCAL.items():
            self.assertEqual(self.schema(app, headers), 200, case)
        os.environ["LYN_ADMIN_HOSTS"] = f"{TUNNEL},myapp.test"
        for method, path in ADMIN_PATHS:
            with self.subTest(path):
                self.assertEqual(call(app, method, path, REMOTE["its own name"]).status, 403)
                self.assertEqual(call(app, method, path, REMOTE["CF-Connecting-IP"]).status, 403)
                self.assertEqual(call(app, method, path, peer="192.168.1.20").status, 403)
        for case, headers in REMOTE.items():
            with self.subTest(case):
                self.assertEqual(self.schema(app, headers), 403)
        told = call(app, "GET", "/_lyn/admin", REMOTE["CF-Connecting-IP"]).body_string
        self.assertIn("came through a proxy or tunnel, cf-connecting-ip: 203.0.113.9", told)
        self.assertNotIn("proxy", call(app, "GET", "/_lyn/admin", REMOTE["CF-Connecting-IP"], peer="192.168.1.20").body_string)
        self.assertEqual(self.schema(app, {"host": "myapp.test"}), 200)
        # Also when only the console's own option turned the sign-in off
        self.users()
        app.admin(require_login=False)
        os.environ["LYN_ADMIN_PASSWORD"] = "s3cret-enough"
        self.assertEqual(self.schema(app), 200)
        self.assertEqual(self.schema(app, REMOTE["CF-Connecting-IP"]), 403)

    def test_the_quick_sign_in(self) -> None:
        self.users()
        app = self.app()
        for case, headers in LOCAL.items():
            with self.subTest(case):
                self.assertIn("root@x.io", call(app, "GET", "/_lyn/admin/login", headers).body_string)
                self.assertEqual(self.quick(app, headers).status, 200)
        elsewhere = {"DNS rebinding": {"host": "evil.test"}, "the network": {"host": "192.168.1.5"}, "a name": {"host": "127.evil.example"}}
        for allowed in ("", f"{TUNNEL}, evil.test, 127.evil.example"):  # what the refusal of an unknown Host suggests
            os.environ["LYN_ADMIN_HOSTS"] = allowed
            for case, headers in {**REMOTE, **elsewhere, **{h: {"host": h} for h in ODD_HOSTS}}.items():
                with self.subTest(case, allowed=allowed):
                    self.assertNotIn("root@x.io", call(app, "GET", "/_lyn/admin/login", headers).body_string)
                    res = self.quick(app, headers)
                    self.assertEqual((res.status, res.headers.get("set-cookie")), (403, None))
        self.assertEqual(self.quick(app, peer="192.168.1.20").status, 403)
        # At a name of the developer's own, the page says where to go
        hint = '"openAtLocalhost":true'
        self.assertIn(hint, call(app, "GET", "/_lyn/admin/login", {"host": "evil.test"}).body_string)
        self.assertNotIn(hint, call(app, "GET", "/_lyn/admin/login").body_string)
        Db.table("users").where("id", 1).update({"role": "member"})  # nobody to sign in as
        self.assertNotIn(hint, call(app, "GET", "/_lyn/admin/login").body_string)
        os.environ["LYN_ADMIN_PASSWORD"] = "s3cret-enough"
        self.assertNotIn(hint, call(app, "GET", "/_lyn/admin/login", {"host": "evil.test"}).body_string)
        del os.environ["LYN_ADMIN_PASSWORD"]
        Db.connection().execute("DROP TABLE users")
        self.assertNotIn(hint, call(app, "GET", "/_lyn/admin/login", {"host": "evil.test"}).body_string)

    def test_whatever_protects_the_console_ends_the_quick_sign_in(self) -> None:
        self.users()
        for how in ({"ability": "admin"}, {"guard": lambda r: True}, {"authenticate": lambda who, password: None}):
            with self.subTest(how):
                app = self.app()
                session = session_of(self.quick(app))
                self.assertEqual(self.schema(app, cookie=session), 200)
                assert app._admin is not None
                for name, value in how.items():  # as app.admin(**how) does, for a console that stays a local one
                    setattr(app._admin, name, value)
                self.assertEqual(self.quick(app).status, 403)
                self.assertNotIn("root@x.io", call(app, "GET", "/_lyn/admin/login").body_string)
                if "guard" not in how:
                    self.assertEqual(self.schema(app, cookie=session), 401)
        for key in ("LYN_ADMIN_PASSWORD", "LYN_ADMIN_PASSWORD_HASH"):
            with self.subTest(key):
                app = self.app()
                session = session_of(self.quick(app))
                os.environ[key] = "s3cret-enough"
                self.assertEqual(self.quick(app).status, 403)
                self.assertEqual(self.schema(app, cookie=session), 401)
                app.admin()
                del os.environ[key]  # a console set up with a password doesn't fall back to one without
                self.assertEqual(self.quick(app).status, 403)

    def test_a_quick_session_works_at_this_computer_only(self) -> None:
        self.users()
        app = self.app()
        session = session_of(self.quick(app))
        self.assertEqual(self.schema(app, cookie=session), 200)
        self.assertEqual(call(app, "GET", "/mine", {"cookie": session}).status, 200)
        for case in ("Host rewritten", "X-Real-IP", "CF-Connecting-IP", "Forwarded"):
            with self.subTest(case):
                self.assertEqual(self.schema(app, REMOTE[case], session), 403)
                self.assertEqual(call(app, "GET", "/mine", {**REMOTE[case], "cookie": session}).status, 401)
        self.assertEqual(call(app, "GET", "/mine", {"cookie": session}, peer="192.168.1.20").status, 401)
        self.assertEqual(call(self.app(hot=False), "GET", "/mine", {"cookie": session}).status, 401)
        os.environ["APP_ENV"] = "production"
        self.assertEqual(call(app, "GET", "/mine", {"cookie": session}).status, 401)

    def test_a_session_that_does_not_say_how_it_was_made_ends(self) -> None:
        payload = json.dumps({"user": {"id": 1, "role": "admin"}, "_exp": time.time() + 900, "_iat": time.time(), "_sid": "a"})
        b64 = base64.urlsafe_b64encode(payload.encode()).rstrip(b"=").decode()
        signed = f"{b64}.{hmac.new(Auth.derived_key('admin_session'), b64.encode(), hashlib.sha256).hexdigest()}"
        self.assertIsNone(AdminPanel.decode_session(signed))
        self.assertIsNone(AdminPanel.decode_session(signed, quick=True))
        # One of the app's own verifier says so
        app = self.app()
        app.admin(authenticate=lambda who, password: {"id": 5, "role": "admin"} if password == "right" else None)
        res = call(app, "POST", "/_lyn/admin/api/login", body={"email": "ann", "password": "right"})
        self.assertEqual(self.schema(app, cookie=session_of(res)), 200)

    def test_an_account_deleted_during_the_quick_sign_in_gets_no_session(self) -> None:
        self.users()
        app = self.app()
        with patch.object(AdminPanel, "_db_credential", return_value=None):
            res = self.quick(app)
        self.assertEqual((res.status, res.headers.get("set-cookie")), (403, None))

    def test_a_password_lets_visitors_of_a_tunnel_sign_in_at_an_allowed_name(self) -> None:
        os.environ["LYN_ADMIN_PASSWORD"] = "s3cret-enough"
        app = self.app()
        name = REMOTE["its own name"]
        for path in ("/_lyn/admin", "/_lyn/admin/login", "/_lyn/admin/api/schema"):
            res = call(app, "GET", path, name)
            self.assertEqual(res.status, 403)  # a password doesn't switch the Host check off in development
            self.assertIn("LYN_ADMIN_HOSTS", res.body_string)
        self.assertEqual(call(app, "GET", "/_lyn/admin/login").status, 200)
        os.environ["LYN_ADMIN_HOSTS"] = TUNNEL
        login = {"email": "admin", "password": "s3cret-enough"}
        for headers in (name, REMOTE["Host rewritten"]):
            res = call(app, "POST", "/_lyn/admin/api/login", headers, login)
            self.assertEqual(self.schema(app, headers, session_of(res)), 200)
        # A deployed console answers at its name without that setting
        del os.environ["LYN_ADMIN_HOSTS"]
        self.assertEqual(call(self.app(hot=False).admin(), "GET", "/_lyn/admin/login", name).status, 200)
        app.admin()
        self.assertEqual(call(app, "GET", "/_lyn/admin/login", name).status, 403)
        os.environ["APP_ENV"] = "production"
        self.assertEqual(call(app, "GET", "/_lyn/admin/login", name).status, 200)


class ServeTest(VisitorCase):
    """Over sockets, to what `lynpy serve` starts: the headers as they were sent, from this computer and its network."""

    def serve(self, *options: str) -> int:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = int(probe.getsockname()[1])
        env = {k: v for k, v in os.environ.items() if not k.startswith("LYN_")}
        env |= {"PYTHONPATH": ROOT, "PYTHONUNBUFFERED": "1", "LYN_APP_SECRET": SECRET}
        self.log = tempfile.TemporaryFile("w+", encoding="utf-8")
        self.addCleanup(self.log.close)
        server = subprocess.Popen([sys.executable, "-m", "lyn", "serve", self.root, f"--port={port}", *options],
                                  stdout=self.log, stderr=subprocess.STDOUT, env=env)  # fmt: skip
        self.addCleanup(server.wait)
        self.addCleanup(server.terminate)
        for _ in range(200):
            if self.status(port) or server.poll() is not None:
                break
            time.sleep(0.05)
        return port

    @staticmethod
    def raw(port: int, *lines: str, path: str = "/_lyn/studio/api/overview", to: str = "127.0.0.1", host: str = "localhost",
            until: bytes = b"") -> str:  # fmt: skip
        """The answer to a request with these header lines, sent as they are; "" without one."""
        try:
            with socket.create_connection((to, port), timeout=10) as sock:
                head = [f"GET {path} HTTP/1.1", f"Host: {host}:{port}", "X-Lyn-Studio: 1", "X-Lyn-Admin: 1", "Connection: close", *lines]
                sock.sendall(("\r\n".join(head) + "\r\n\r\n").encode("latin-1"))
                answer = b""
                while (piece := sock.recv(65536)) and not (until and until in answer + piece):
                    answer += piece
                return (answer + piece).decode("utf-8", "replace")
        except OSError:
            return ""

    def status(self, port: int, *lines: str, **where: Any) -> int:
        m = re.match(r"HTTP/1\.[01] (\d+)", self.raw(port, *lines, **where))
        return int(m.group(1)) if m else 0

    def test_requests_as_they_were_sent(self) -> None:
        port = self.serve()
        stream = "Accept: text/event-stream"
        self.assertEqual(self.status(port), 200)
        self.assertEqual(self.status(port, "X-Forwarded-For: 127.0.0.1", "X-Forwarded-Proto: http"), 200)
        self.assertIn("data: ", self.raw(port, stream, path="/_lyn/hmr", until=b"data: "))
        for line in ("X-Forwarded-For: 203.0.113.9", "CF-Connecting-IP: 203.0.113.9", "True-Client-IP: 203.0.113.9",
                     "X-Client-IP: 203.0.113.9", 'Forwarded: for="127.0.0.1" for=203.0.113.9'):  # fmt: skip
            with self.subTest(line):
                self.assertEqual(self.status(port, line), 404)
                self.assertEqual(self.status(port, line, path="/_lyn/hmr"), 404)
                self.assertEqual(self.status(port, line, stream, path="/_lyn/hmr", until=b"data: "), 404)
                self.assertEqual(self.status(port, line, path="/_lyn/admin/api/schema"), 403)
                self.assertEqual(self.status(port, line, path="/"), 200)
        for name in ("X_Forwarded_For", "X.Forwarded.For", "x-forwarded_for", "X-Forwarded-For"):
            with self.subTest(name):
                self.assertEqual(self.status(port, "X-Forwarded-For: 203.0.113.9", f"{name}: 127.0.0.1"), 404)
                self.assertEqual(self.status(port, f"{name}: 127.0.0.1", "X-Forwarded-For: 203.0.113.9"), 404)
        # A line the parser would join to the next one, or stop at
        for broken in (("X-A: b", " c"), ("X-A",), ("X-A : b",), ("X-A: b\rX-B: c",)):
            with self.subTest(broken):
                self.assertEqual(self.status(port, *broken, "X-Forwarded-For: 203.0.113.9"), 400)

    def test_bytes_no_browser_sends(self) -> None:
        port = self.serve()
        pages = {"/_lyn/studio": 404, "/_lyn/studio/api/overview": 404, "/_lyn/admin/api/schema": 403, "/_lyn/hmr": 404}
        for odd in ("\xff\xfe", "\xed\xa0\x80", "\x00", "localhost\x00.evil.test", "[::1", "[::1]\xff", "http://[::1", "//", ":", "a" * 5000):
            for path, refused in pages.items():
                with self.subTest(odd[:20], path=path):
                    host = self.raw(port, path=path, host=odd).split("\r\n", 1)[0]
                    self.assertRegex(host, f" (?:400|{refused}) ")
                    self.assertIn(self.status(port, f"Origin: {odd}", path=path), (400, refused))
                    self.assertIn(self.status(port, f"Sec-Fetch-Site: {odd}", path=path), (400, refused))
        self.log.seek(0)
        self.assertNotIn("Traceback", self.log.read())
        self.assertTrue(is_cross_site(Request.build(headers={"host": "localhost", "origin": "http://[::1"})))
        res = call(self.app(), "POST", "/_lyn/rpc", {"x-lyn-rpc": "1", "origin": "http://[::1"}, {"fn": "x", "args": []})
        self.assertEqual(res.status, 403)

    def test_a_server_on_every_address(self) -> None:
        port = self.serve("--host=0.0.0.0")
        self.assertEqual(self.status(port), 200)
        self.log.seek(0)
        self.assertIn(f"Lyn Admin UI:  http://localhost:{port}/_lyn/admin", self.log.read())  # where the quick sign-in works
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            try:
                sock.connect(("192.0.2.1", 9))  # sends nothing; tells which address this computer would use
                address = str(sock.getsockname()[0])
            except OSError:
                address = "127.0.0.1"
        if address.startswith("127."):
            self.skipTest("this computer has no network address")
        self.assertEqual(self.status(port, to=address, path="/"), 200)
        for lines in ((), ("X-Forwarded-For: 127.0.0.1",), ("X-Real-IP: 127.0.0.1", "Forwarded: for=127.0.0.1")):
            for host in ("localhost", address):
                with self.subTest(lines, host=host):
                    self.assertEqual(self.status(port, *lines, to=address, host=host), 404)
                    self.assertEqual(self.status(port, *lines, to=address, host=host, path="/_lyn/hmr"), 404)
                    self.assertEqual(self.status(port, *lines, to=address, host=host, path="/_lyn/admin/api/schema"), 403)

    def test_a_connection_without_an_address_is_dropped(self) -> None:
        """The system may give none for a connection that was reset before it was accepted."""
        seen: list[str] = []
        app = self.app()
        app.use(lambda req, following: (seen.append(req.path), following(req))[1])
        accept = _LynHTTPServer.get_request
        for address in (None, "", ("", 0)):
            with self.subTest(address), patch.object(_LynHTTPServer, "get_request", lambda server: (accept(server)[0], address)):
                server = DevServer(app, port=0, quiet=True)
                server.start(background=True)
                try:
                    self.assertEqual(self.raw(server.port), "")
                    self.assertEqual(self.raw(server.port, path="/"), "")
                finally:
                    server.stop()
        self.assertEqual(seen, [])


if __name__ == "__main__":
    unittest.main()
