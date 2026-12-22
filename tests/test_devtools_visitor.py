"""Who counts as the developer at this computer. A tunnel (ngrok, cloudflared) or a reverse proxy connects from 127.0.0.1
for visitors anywhere: they must not get Studio, the Admin Console without a password, or its quick sign-in."""

from __future__ import annotations

import os
import re
import socket
import subprocess
import sys
import time
import unittest
from typing import Any

from devtools_base import SECRET, DevtoolsCase, call, cookies
from lyn import App, Db
from lyn._net import is_local_host, is_local_visitor, is_loopback, remote_header
from lyn.http.app import is_cross_site
from lyn.http.request import Request
from lyn.http.response import Response
from lyn.integrations.django import DjangoAdapter

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TUNNEL_NAME = "abc.example-tunnel.dev"
# What visitors of a tunnel send: its own name, or the Host rewritten to localhost, with each kind of header
TUNNELS: dict[str, dict[str, str]] = {
    "its own name": {"host": TUNNEL_NAME, "x-forwarded-for": "203.0.113.9", "origin": f"https://{TUNNEL_NAME}"},
    "Host rewritten": {"host": "localhost:8080", "x-forwarded-for": "203.0.113.9"},
    "a visitor who says 127.0.0.1": {"x-forwarded-for": "127.0.0.1, 203.0.113.9"},
    "IPv6": {"x-forwarded-for": "2001:db8::7"},
    "X-Real-IP": {"x-real-ip": "203.0.113.9"},
    "CF-Connecting-IP": {"host": "127.0.0.1:8080", "cf-connecting-ip": "203.0.113.9"},
    "CF-Connecting-IPv6": {"cf-connecting-ipv6": "2001:db8::7"},
    "True-Client-IP": {"true-client-ip": "203.0.113.9"},
    "X-Client-IP": {"x-client-ip": "203.0.113.9"},
    "X-Cluster-Client-IP": {"x-cluster-client-ip": "203.0.113.9"},
    "Fly-Client-IP": {"fly-client-ip": "203.0.113.9"},
    "Fastly-Client-IP": {"fastly-client-ip": "203.0.113.9"},
    "one that contradicts another": {"x-forwarded-for": "127.0.0.1", "x-real-ip": "203.0.113.9"},
    "a tunnel in front of a local proxy": {"x-forwarded-for": "203.0.113.9:4000, 127.0.0.1"},
    "Forwarded": {"forwarded": 'for=127.0.0.1, for="[2001:db8::7]:4711";proto=https'},
    "Forwarded after a quote the visitor left open": {"forwarded": 'for="127.0.0.1:, for="203.0.113.9:4711";host="localhost:8080"'},
    "the same with a bracket": {"forwarded": 'for="[::1], for="[2001:db8::7]:4711"'},
    "the same without quotes of its own": {"forwarded": 'for="127.0.0.1:, for=203.0.113.9'},
    "a quote left open in another part": {"forwarded": 'for=127.0.0.1;by=", for=203.0.113.9'},
    "more than an address": {"x-forwarded-for": "127.0.0.1:80 203.0.113.9"},
    "an address with a zone": {"x-forwarded-for": "::1%203.0.113.9"},
    "half a bracket": {"x-forwarded-for": "[127.0.0.1"},
    "digits of another script": {"x-forwarded-for": "127.0.0.1:\u0661"},
    "an address it hides": {"x-forwarded-for": "unknown"},
    "a name it made up": {"forwarded": "for=_hidden"},
    "only the name": {"x-forwarded-host": TUNNEL_NAME},
    "only the name, elsewhere": {"x-original-host": TUNNEL_NAME},
    "a name behind a local address": {"x-forwarded-for": "127.0.0.1", "x-forwarded-host": TUNNEL_NAME},
    "Forwarded that contradicts the rest": {"x-forwarded-for": "127.0.0.1", "forwarded": "for=203.0.113.9"},
    "X-Original-Forwarded-For": {"x-forwarded-for": "127.0.0.1", "x-original-forwarded-for": "203.0.113.9"},
    "a network far away": {"x-forwarded-for": "127.0.0.1", "cf-ray": "8c1-SIN"},
    "another one": {"x-forwarded-for": "127.0.0.1", "cdn-loop": "cloudflare"},
    "a proxy that doesn't say for whom": {"x-forwarded-proto": "https"},
    "the same, Forwarded": {"forwarded": "proto=https;host=localhost"},
    "the same, Via": {"via": "1.1 edge"},
    "a name with underscores": {"x_real_ip": "203.0.113.9"},
    "a name with dots": {"x.forwarded.for": "203.0.113.9"},
    "a name that hides another": {"x-forwarded-for": "203.0.113.9", "x_forwarded_for": "127.0.0.1"},
}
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
    "Forwarded": {"forwarded": 'for="[::1]:4711";proto=http', "x-real-ip": "::1"},
    "two local proxies": {"x-forwarded-for": "127.0.0.1:50122, ::ffff:127.0.0.1"},
    "a local proxy that asks for an address": {"host": "127.0.0.1:8080", "x-forwarded-for": "127.0.0.1", "x-forwarded-host": "localhost:9000"},
    "a list with an end missing": {"x-forwarded-for": "127.0.0.1, "},
    "an empty header": {"x-forwarded-for": "", "x-forwarded-host": " "},
}  # fmt: skip


class RuleTest(unittest.TestCase):
    def test_addresses_and_hosts(self) -> None:
        for ip in ("127.0.0.1", "127.8.9.10", "::1", "0:0:0:0:0:0:0:1", "::ffff:127.0.0.1", " 127.0.0.1 ", "localhost"):
            self.assertTrue(is_loopback(ip), ip)
        for ip in ("", None, "128.0.0.1", "10.0.0.1", "0.0.0.0", "::", "::2", "::ffff:10.0.0.1", "2001:db8::1", "127.0.0.1.evil.test",
                   "127.1", "2130706433", "0127.0.0.1", "unknown"):  # fmt: skip
            self.assertFalse(is_loopback(ip), ip)
        for host in ("localhost", "LOCALHOST:8080", "a.localhost", "127.0.0.1:80", "[::1]", "[::1]:80", "::1"):
            self.assertTrue(is_local_host(host), host)
        for host in ("", ":80", "[]", "[::1", "evil.test", "localhost.evil.test", "evillocalhost", "localhost@evil.test", "[::1].evil.test", "[::1]\xff:80", "[::1]:80:90",
                     "192.168.1.5", "0.0.0.0", "[2001:db8::1]"):  # fmt: skip
            self.assertFalse(is_local_host(host), host)

    def test_a_visitor_of_a_tunnel_is_not_at_this_computer(self) -> None:
        for case, headers in TUNNELS.items():
            with self.subTest(case):
                self.assertIsNotNone(remote_header({"host": "localhost", **headers}))
                self.assertFalse(is_local_visitor(Request.build(headers={"host": "localhost", **headers})))
        for case, headers in LOCAL.items():
            with self.subTest(case):
                self.assertIsNone(remote_header({"host": "localhost", **headers}))
                self.assertTrue(is_local_visitor(Request.build(headers={"host": "localhost", **headers}, remote_ip="::1")))

    def test_headers_never_make_somebody_local(self) -> None:
        for peer in ("192.168.1.20", ""):
            self.assertFalse(is_local_visitor(Request.build(headers={"x-forwarded-for": "127.0.0.1", "host": "localhost"}, remote_ip=peer)))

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
            self.assertFalse(is_local_visitor(req))
        split = Request.from_asgi({"client": ("127.0.0.1", 1), "headers": [(b"cookie", b"a=1"), (b"cookie", b"b=2")]}, b"")
        self.assertEqual(split.cookies, {"a": "1", "b": "2"})  # HTTP/2 sends them apart

    def test_the_address_that_connected_counts_not_the_one_a_proxy_named(self) -> None:
        """`trusted_proxies` says whose X-Forwarded-For names the client for rate limits. Everybody in that range could
        otherwise say 127.0.0.1. Uvicorn's own such setting has changed the address before it comes here."""
        req = Request.build(headers={"x-forwarded-for": "127.0.0.1"}, remote_ip="192.168.1.20")
        req.trusted_proxies = ["192.168.0.0/16"]
        self.assertEqual((req.client_ip, is_local_visitor(req)), ("127.0.0.1", False))
        scope = {"client": ("127.0.0.1", 0), "headers": [(b"host", b"localhost")]}
        self.assertTrue(is_local_visitor(Request.from_asgi(scope, b"")))
        for name in (b"x-forwarded-for", b"forwarded", b"x-real-ip"):
            value = b"for=127.0.0.1" if name == b"forwarded" else b"127.0.0.1"
            self.assertFalse(is_local_visitor(Request.from_asgi({**scope, "headers": [*scope["headers"], (name, value)]}, b"")))

    def test_a_server_that_folds_names_or_gives_no_address(self) -> None:
        """Under WSGI a visitor's X_Forwarded_For can have replaced the tunnel's X-Forwarded-For."""
        environ = {"REMOTE_ADDR": "127.0.0.1", "HTTP_HOST": "localhost"}
        self.assertTrue(is_local_visitor(Request.from_wsgi(environ)))
        self.assertFalse(is_local_visitor(Request.from_wsgi({**environ, "HTTP_X_FORWARDED_FOR": "127.0.0.1"})))
        self.assertFalse(is_local_visitor(Request.from_wsgi({**environ, "REMOTE_ADDR": ""})))  # a Unix socket
        self.assertFalse(is_local_visitor(Request.from_wsgi({"HTTP_HOST": "localhost"})))
        self.assertFalse(is_local_visitor(Request.from_asgi({"headers": [], "client": None}, b"")))

        class Django:
            method, path = "GET", "/"

            def __init__(self, **meta: str) -> None:
                self.META = meta

        self.assertTrue(is_local_visitor(DjangoAdapter.lyn_request(Django(**environ))))
        self.assertFalse(is_local_visitor(DjangoAdapter.lyn_request(Django(**environ, HTTP_X_REAL_IP="127.0.0.1"))))
        self.assertFalse(is_local_visitor(DjangoAdapter.lyn_request(Django(HTTP_HOST="localhost"))))


class ConsolesTest(DevtoolsCase):
    def quick(self, app: App, headers: dict[str, str]) -> Response:
        return call(app, "POST", "/_lyn/admin/api/dev-login", {"x-lyn-admin": "1", **headers}, {"id": 1})

    def schema(self, app: App, headers: dict[str, str], cookie: str = "") -> Response:
        return call(app, "GET", "/_lyn/admin/api/schema", {"x-lyn-admin": "1", "cookie": cookie, **headers})

    def test_studio(self) -> None:
        app = self.app()

        def studio(app: App, headers: dict[str, str]) -> int:
            return call(app, "GET", "/_lyn/studio/api/overview", {"x-lyn-studio": "1", **headers}).status

        for allowed in ("", f"{TUNNEL_NAME},myapp.test"):
            os.environ["LYN_STUDIO_HOSTS"] = allowed
            for case, headers in LOCAL.items():
                self.assertEqual(studio(app, headers), 200, case)
            for case, headers in TUNNELS.items():
                with self.subTest(case, allowed=allowed):
                    self.assertEqual(studio(app, headers), 404)
                    self.assertEqual(call(app, "GET", "/_lyn/studio", headers).status, 404)
                    self.assertEqual(call(app, "GET", "/_lyn/hmr", headers).status, 404)
        self.assertEqual(studio(app, {"host": "myapp.test"}), 200)
        self.assertEqual(studio(app, {"host": "myapp.test", "x-forwarded-for": "127.0.0.1", "x-forwarded-host": "myapp.test"}), 200)
        refused = app._studio.refusal(Request.build(headers={"host": "localhost", "x-real-ip": "203.0.113.9"}))
        self.assertIn("x-real-ip: 203.0.113.9", refused.body_string if refused else "")  # for the log
        # A guard decides on its own
        os.environ["LYN_STUDIO_HOSTS"] = ""
        guarded = self.app().studio(guard=lambda r: True)
        self.assertEqual(studio(guarded, {"host": "localhost", "x-forwarded-for": "203.0.113.9"}), 200)

    def test_the_console_of_an_app_without_a_sign_in(self) -> None:
        app = self.app()
        for case, headers in LOCAL.items():
            self.assertEqual(self.schema(app, headers).status, 200, case)
        os.environ["LYN_ADMIN_HOSTS"] = f"{TUNNEL_NAME},myapp.test"
        for case, headers in TUNNELS.items():
            with self.subTest(case):
                self.assertEqual(self.schema(app, headers).status, 403)
        self.assertIn("x-forwarded-for: 203.0.113.9", self.schema(app, TUNNELS["its own name"]).body_string)
        self.assertEqual(self.schema(app, {"host": "myapp.test"}).status, 200)

    def test_the_quick_sign_in(self) -> None:
        self.users(("Root", "admin"))
        app = self.app()
        for case, headers in LOCAL.items():
            with self.subTest(case):
                self.assertIn("root@x.io", call(app, "GET", "/_lyn/admin/login", headers).body_string)
                self.assertEqual(self.quick(app, headers).status, 200)
        for allowed in ("", f"{TUNNEL_NAME}, evil.test"):  # what the refusal of an unknown Host suggests
            os.environ["LYN_ADMIN_HOSTS"] = allowed
            for case, headers in {**TUNNELS, "DNS rebinding": {"host": "evil.test"}, "the network": {"host": "192.168.1.5"}}.items():
                with self.subTest(case, allowed=allowed):
                    self.assertNotIn("root@x.io", call(app, "GET", "/_lyn/admin/login", headers).body_string)
                    res = self.quick(app, headers)
                    self.assertEqual((res.status, cookies(res)), (403, ""))

    def test_at_another_name_the_page_says_where_the_quick_sign_in_is(self) -> None:
        self.users(("Root", "admin"))
        app = self.app()
        os.environ["LYN_ADMIN_HOSTS"] = f"myapp.test,{TUNNEL_NAME}"
        shown = lambda app, headers: '"openAtLocalhost":true' in call(app, "GET", "/_lyn/admin/login", headers).body_string  # noqa: E731
        self.assertTrue(shown(app, {"host": "myapp.test"}))
        for case, headers in {**LOCAL, **TUNNELS}.items():
            with self.subTest(case):
                self.assertFalse(shown(app, headers))
        os.environ["LYN_ADMIN_PASSWORD"] = "s3cret-enough"
        self.assertFalse(shown(app, {"host": "myapp.test"}))
        del os.environ["LYN_ADMIN_PASSWORD"]
        Db.connection().execute("DROP TABLE users")
        self.assertFalse(shown(app, {"host": "myapp.test"}))

    def test_a_quick_session_works_at_this_computer_only(self) -> None:
        self.users(("Root", "admin"))
        app = self.app(files={"ui/pages/index.lynpy": '@route("/mine")\n@auth("admin")\ndef mine():\n    return {"ok": True}\n\n'
                                                      "def Index():\n    return <p>hi</p>\n"})  # fmt: skip
        session = next(p for p in cookies(self.quick(app, LOCAL["localhost"])).split("; ") if p.startswith("_lyn_admin_session"))
        self.assertEqual(self.schema(app, LOCAL["localhost"], session).status, 200)
        self.assertEqual(call(app, "GET", "/mine", {"cookie": session}).status, 200)
        for case in ("Host rewritten", "X-Real-IP", "Forwarded"):
            with self.subTest(case):
                self.assertEqual(self.schema(app, TUNNELS[case], session).status, 403)
                self.assertEqual(call(app, "GET", "/mine", {**TUNNELS[case], "cookie": session}).status, 401)
        # It ends when something else decides who gets in
        app.admin(ability="admin")
        self.assertEqual(self.schema(app, LOCAL["localhost"], session).status, 401)
        self.assertEqual(self.schema(app, TUNNELS["Host rewritten"], session).status, 401)
        # which lets visitors of a tunnel sign in, with a password
        app = self.app()
        os.environ["LYN_ADMIN_PASSWORD"] = "s3cret-enough"
        self.assertEqual(self.schema(app, LOCAL["localhost"], session).status, 401)
        for case in ("Host rewritten", "X-Real-IP"):
            sent = {"x-lyn-admin": "1", **TUNNELS[case]}
            res = call(app, "POST", "/_lyn/admin/api/login", sent, {"email": "admin", "password": "s3cret-enough"})
            self.assertEqual(self.schema(app, TUNNELS[case], cookies(res)).status, 200)


class ServeTest(DevtoolsCase):
    """Over sockets, to what `lynpy serve` starts: the headers as they were sent, from this computer and its network."""

    def serve(self, *options: str) -> int:
        self.write("ui/pages/index.lynpy", "def Index():\n    return <p>hi</p>\n")
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = int(probe.getsockname()[1])
        env = {k: v for k, v in os.environ.items() if not k.startswith("LYN_")}
        env |= {"PYTHONPATH": ROOT, "PYTHONUNBUFFERED": "1", "LYN_APP_SECRET": SECRET}
        self.log = open(os.path.join(self.folder(), "serve.log"), "w+", encoding="utf-8")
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

    def said(self) -> str:
        self.log.seek(0)
        return self.log.read()

    @staticmethod
    def raw(port: int, *lines: str, path: str = "/_lyn/studio/api/overview", to: str = "127.0.0.1", host: str = "localhost") -> str:
        """The answer to a request with these header lines, sent as they are; "" without one."""
        try:
            with socket.create_connection((to, port), timeout=10) as sock:
                head = [f"GET {path} HTTP/1.1", f"Host: {host}:{port}", "X-Lyn-Studio: 1", "X-Lyn-Admin: 1", "Connection: close", *lines]
                sock.sendall(("\r\n".join(head) + "\r\n\r\n").encode("latin-1"))
                answer = b""
                while piece := sock.recv(65536):
                    answer += piece
                return answer.decode("utf-8", "replace")
        except OSError:
            return ""

    def status(self, port: int, *lines: str, **where: Any) -> int:
        m = re.match(r"HTTP/1\.[01] (\d+)", self.raw(port, *lines, **where))
        return int(m.group(1)) if m else 0

    def test_requests_as_they_were_sent(self) -> None:
        port = self.serve()
        self.assertEqual(self.status(port), 200)
        self.assertEqual(self.status(port, "X-Forwarded-For: 127.0.0.1", "X-Forwarded-Proto: http"), 200)
        for name in ("X_Forwarded_For", "X.Forwarded.For", "x-forwarded_for", "X-Forwarded-For"):
            with self.subTest(name):
                self.assertEqual(self.status(port, "X-Forwarded-For: 203.0.113.9", f"{name}: 127.0.0.1"), 404)
                self.assertEqual(self.status(port, f"{name}: 127.0.0.1", "X-Forwarded-For: 203.0.113.9"), 404)
                admin = self.raw(port, f"{name}: 127.0.0.1", "X-Forwarded-For: 203.0.113.9", path="/_lyn/admin/api/schema")
                self.assertIn(" 403 ", admin.split("\r\n", 1)[0])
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
                    self.assertIn(self.status(port, f"Sec-Fetch-Site: {odd}", path=path), (200, 400, 403) if path != "/_lyn/admin/api/schema" else (400, 403))
        self.assertNotIn("Traceback", self.said())
        self.assertTrue(is_cross_site(Request.build(headers={"host": "localhost", "origin": "http://[::1"})))
        res = call(self.app(), "POST", "/_lyn/rpc", {"x-lyn-rpc": "1", "origin": "http://[::1"}, {"fn": "x", "args": []})
        self.assertEqual(res.status, 403)

    def test_a_server_on_every_address(self) -> None:
        port = self.serve("--host=0.0.0.0")
        self.assertEqual(self.status(port), 200)
        self.assertIn(f"Lyn Admin UI:  http://localhost:{port}/_lyn/admin", self.said())  # where the quick sign-in works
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
                    self.assertEqual(self.status(port, *lines, to=address, host=host, path="/_lyn/admin/api/schema"), 403)


if __name__ == "__main__":
    unittest.main()
