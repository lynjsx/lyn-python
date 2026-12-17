"""Regression tests for feedback/hardening-round2.md. Each test names the item it belongs to."""

from __future__ import annotations

import asyncio
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch

from lyn import App, Auth, Cache, Db, DevServer, Live, Queue, Service
from lyn import admin_panel as admin_mod
from lyn.admin_panel import AdminPanel
from lyn.cache import FileStore, MemoryStore, RedisStore
from lyn.errors import RpcError, ValidationError
from lyn.http import dev_server as dev_mod
from lyn.http.request import Request
from lyn.http.response import Response
from lyn.mail import LogDriver, Message
from lyn.permissions import Permissions
from lyn.queue import QueueManager
from lyn.runtime.helpers import validate
from lyn.runtime.server_registry import RateLimiter
from lyn.ui.kit import UiError, UiKit
from lyn.ui.studio import render_demo

from test_feedback1_security import INDEX, call, make_app, rpc

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
# A function called from an event handler is a server function (RPC)
BUTTON = "def Index():\n    return <button onClick={lambda: %s}>go</button>\n"
ADMIN_HDRS = {"host": "localhost", "x-lyn-admin": "1", "content-type": "application/json"}
ENV_KEYS = (
    "LYN_APP_SECRET", "LYN_ENV", "APP_ENV", "LYN_SERVICE_SECRET", "LYN_SPLIT_ROLE",
    "LYN_ADMIN_PASSWORD", "LYN_ADMIN_PASSWORD_HASH", "LYN_ADMIN_EMAIL", "LYN_ADMIN_USER", "LYN_ADMIN_HOSTS",
)


def _in_processes(code: str, *args: str, count: int = 4) -> list[str]:
    """Runs `code` in `count` Python processes at once and returns what each printed."""
    env = {**os.environ, "PYTHONPATH": os.path.dirname(os.path.dirname(os.path.abspath(admin_mod.__file__)))}
    procs = [
        subprocess.Popen([sys.executable, "-c", code, *args], stdout=subprocess.PIPE, text=True, env=env)
        for _ in range(count)
    ]
    out = [p.communicate(timeout=60)[0] for p in procs]
    assert all(p.returncode == 0 for p in procs)
    return out


class HardeningRound2Test(unittest.TestCase):
    def setUp(self) -> None:
        self._env = {k: os.environ.pop(k, None) for k in ENV_KEYS}
        self._dirs: list[str] = []
        self._servers: list[DevServer] = []
        self._reset()

    def tearDown(self) -> None:
        for srv in self._servers:
            srv.stop()
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._reset()
        for d in self._dirs:
            shutil.rmtree(d, ignore_errors=True)

    @staticmethod
    def _reset() -> None:
        Live.reset()
        Service.reset()
        Permissions.reset()
        Db.reset()
        Auth.reset()
        Auth._generated = None
        Cache.reset()
        Queue.reset()
        AdminPanel.reset_login_limiter()

    def app(self, files: dict[str, str] | None = None, **cfg: object) -> App:
        root, app = make_app(files or {"ui/pages/index.lynpy": INDEX}, **cfg)
        self._dirs.append(root)
        return app

    def tmp(self) -> str:
        d = tempfile.mkdtemp()
        self._dirs.append(d)
        return d

    def serve(self, app: App) -> DevServer:
        srv = DevServer(app, port=0, quiet=True)
        srv.start(background=True)
        self._servers.append(srv)
        return srv

    def raw(self, srv: DevServer, data: bytes) -> bytes:
        """Everything the dev server answers to `data` on one connection."""
        with socket.create_connection(("127.0.0.1", srv.port), timeout=5) as sock:
            sock.sendall(data)
            sock.shutdown(socket.SHUT_WR)
            out = b""
            try:
                while chunk := sock.recv(65536):
                    out += chunk
            except ConnectionError:
                pass
            return out

    # --- H-36 -----------------------------------------------------------------------------------------------

    def test_h36_validation_rules_take_linear_time(self) -> None:
        for rule, value in (("email", "a@" + "." * 40_000 + "@"), ("numeric", "1" * 40_000 + "x")):
            t0 = time.perf_counter()
            with self.assertRaises(ValidationError):
                validate({"v": value}, {"v": rule})
            self.assertLess(time.perf_counter() - t0, 1.0, rule)

    # --- H-37 -----------------------------------------------------------------------------------------------

    def test_h37_dev_server_never_reads_a_body_as_the_next_request(self) -> None:
        srv = self.serve(self.app())
        inner = b"GET /smuggled HTTP/1.1\r\nHost: x\r\n\r\n"
        head = b"POST / HTTP/1.1\r\nHost: x\r\n"
        size = str(len(inner)).encode()
        cases = {
            "chunked": (head + b"Transfer-Encoding: chunked\r\n\r\n", b"501"),
            "both": (head + b"Content-Length: 0\r\nTransfer-Encoding: chunked\r\n\r\n", b"400"),
            "two lengths": (head + b"Content-Length: 0\r\nContent-Length: " + size + b"\r\n\r\n", b"400"),
            "signed length": (head + b"Content-Length: +0\r\n\r\n", b"400"),
            "underscore length": (head + b"Content-Length: 0_0\r\n\r\n", b"400"),
        }
        for name, (data, status) in cases.items():
            out = self.raw(srv, data + inner)
            self.assertEqual(out.count(b"HTTP/1.1 "), 1, name)
            self.assertTrue(out.startswith(b"HTTP/1.1 " + status), (name, out[:60]))

    def test_h37_dev_server_refuses_malformed_headers(self) -> None:
        srv = self.serve(self.app())
        for name, line in {
            "bare CR": b"X-A: 1\rX-B: 2",
            "NUL": b"X-A: 1\x002",
            "space before colon": b"X-A : 1",
            "folded": b"X-A: 1\r\n folded",
            "two hosts": b"Host: evil.example",
        }.items():
            out = self.raw(srv, b"GET / HTTP/1.1\r\nHost: x\r\n" + line + b"\r\nConnection: close\r\n\r\n")
            self.assertTrue(out.startswith(b"HTTP/1.1 400"), (name, out[:60]))
        many = b"".join(b"X-%d: " % i + b"a" * 4000 + b"\r\n" for i in range(40))
        self.assertIn(b" 431 ", self.raw(srv, b"GET / HTTP/1.1\r\nHost: x\r\n" + many + b"\r\n")[:20])
        ok = self.raw(srv, b"GET / HTTP/1.1\r\nHost: x\r\nX-A: \xc3\xa9\ttab\r\nConnection: close\r\n\r\n")
        self.assertTrue(ok.startswith(b"HTTP/1.1 200"), ok[:60])
        self.assertNotIn(b"Python/", ok)

    def test_h37_dev_server_drops_slow_clients(self) -> None:
        with patch.object(DevServer, "HEADER_TIMEOUT", 0.6, create=True), patch.object(DevServer, "BODY_TIMEOUT", 0.6, create=True):
            srv = self.serve(self.app())
            for start in (b"GET / HTTP/1.1\r\nX-Slow: ", b"POST / HTTP/1.1\r\nHost: x\r\nContent-Length: 100\r\n\r\n"):
                with socket.create_connection(("127.0.0.1", srv.port), timeout=0.1) as sock:
                    sock.sendall(start)
                    t0, closed = time.monotonic(), False
                    while not closed and time.monotonic() - t0 < 4:
                        try:
                            sock.sendall(b"a")  # a byte now and then, so no single read times out
                            closed = sock.recv(100) == b""
                        except TimeoutError:
                            pass
                        except ConnectionError:
                            closed = True
                    self.assertTrue(closed, start)

    def test_h37_dev_server_caps_connections(self) -> None:
        with patch.object(dev_mod._LynHTTPServer, "max_connections", 3, create=True):
            srv = self.serve(self.app())
            held = [socket.create_connection(("127.0.0.1", srv.port), timeout=5) for _ in range(3)]
            time.sleep(0.3)
            try:
                out = self.raw(srv, b"GET / HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
                self.assertTrue(out == b"" or out.startswith(b"HTTP/1.1 503"), out[:60])
            finally:
                for s in held:
                    s.close()
            time.sleep(0.3)
            out = self.raw(srv, b"GET / HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
            self.assertTrue(out.startswith(b"HTTP/1.1 200"), out[:60])

    def test_h37_wsgi_request_without_a_length_does_not_wait_for_a_body(self) -> None:
        class Socket:
            def read(self, n: int = -1) -> bytes:
                raise AssertionError("would block: the client sends no body")

        req = Request.from_wsgi({"REQUEST_METHOD": "GET", "PATH_INFO": "/", "wsgi.input": Socket()})
        self.assertEqual(req.body, b"")

    def _stream(self, app: App, ip: str = "203.0.113.5", channel: str = "pub", **headers: str) -> Response:
        hdrs = {k.replace("_", "-"): v for k, v in headers.items()}
        return call(app, "GET", f"/_lyn/live?channels={channel}&stream=1&timeout=30", hdrs, ip=ip)

    def test_h37_live_streams_are_limited(self) -> None:
        Live.channel("pub", lambda user=None: True)
        app = self.app(max_live_streams=4, max_live_streams_per_client=2)
        held = [self._stream(app), self._stream(app)]
        self.assertEqual(self._stream(app).status, 429)
        # One /64 is one client
        held += [self._stream(app, ip="2001:db8::1"), self._stream(app, ip="2001:db8::2")]
        self.assertEqual([r.status for r in held], [200] * 4)
        res = self._stream(app, ip="198.51.100.9")
        self.assertEqual((res.status, res.headers.get("retry-after")), (503, "5"))
        # A stream gives its place back when it ends, read or not
        chunks = held[0].iter_bytes()
        next(chunks)
        chunks.close()
        held[1] = held[0]
        again = [self._stream(app), self._stream(app)]
        self.assertEqual([r.status for r in again], [200, 200])

    def test_h37_visitors_behind_an_unnamed_proxy_are_not_one_client(self) -> None:
        Live.channel("pub", lambda user=None: True)
        app = self.app(max_live_streams=50, max_live_streams_per_client=1)
        held = [self._stream(app, ip="10.0.0.2", x_forwarded_for=f"203.0.113.{i}") for i in range(3)]
        self.assertEqual([r.status for r in held], [200] * 3)

    def test_h37_stream_without_an_allowed_channel_ends_at_once(self) -> None:
        app = self.app()
        t0 = time.monotonic()
        res = self._stream(app, channel="private")
        body = b"".join(res.iter_bytes())
        self.assertLess(time.monotonic() - t0, 2.0)
        self.assertIn(b"retry:", body)

    def test_h37_idle_streams_leave_asgi_threads_for_requests(self) -> None:
        Live.channel("pub", lambda user=None: True)
        app = self.app(max_live_streams=100, max_live_streams_per_client=100)

        async def main() -> float:
            loop = asyncio.get_running_loop()
            loop.set_default_executor(ThreadPoolExecutor(2))

            async def request(path: str, query: bytes, stop: asyncio.Event | None) -> None:
                first = True

                async def receive() -> dict:
                    nonlocal first
                    if first:
                        first = False
                        return {"type": "http.request", "body": b"", "more_body": False}
                    assert stop is not None
                    await stop.wait()
                    return {"type": "http.disconnect"}

                async def send(_msg: dict) -> None:
                    pass

                scope = {"type": "http", "method": "GET", "path": path, "query_string": query, "headers": [], "client": ("127.0.0.1", 1)}
                await app.asgi(scope, receive, send)

            stop = asyncio.Event()
            streams = [asyncio.ensure_future(request("/_lyn/live", b"channels=pub&stream=1&timeout=30", stop)) for _ in range(40)]
            await asyncio.sleep(1.0)
            t0 = time.monotonic()
            for _ in range(3):
                await request("/", b"", asyncio.Event())
            took = time.monotonic() - t0
            stop.set()
            await asyncio.gather(*streams)
            return took

        self.assertLess(asyncio.run(main()), 2.0)

    def test_h37_odd_live_cursor_is_a_400(self) -> None:
        app = self.app()
        for since in ("%C2%B2", "9" * 5000, "1%0A%202"):
            self.assertEqual(call(app, "GET", f"/_lyn/live?channels=a&since={since}").status, 400, since[:10])

    # --- H-38 -----------------------------------------------------------------------------------------------

    def test_h38_header_names_and_cookie_parts(self) -> None:
        with self.assertRaises(ValueError):
            Response(b"", headers={"x-a\n": "1"}).header_items()
        good = Auth.encode_session({"id": 1})
        self.assertIn("HttpOnly", Auth.session_cookie(good))
        for kw in ({"name": "a;b"}, {"name": "a\r\nset-cookie"}, {"same_site": "Lax; Domain=evil.example"}):
            with self.assertRaises(ValueError):
                Auth.session_cookie(good, **kw)
        with self.assertRaises(ValueError):
            Auth.session_cookie("x; Domain=evil.example")

    def test_route_patterns_match_the_whole_path(self) -> None:
        app = self.app({"ui/pages/admin.lynpy": "def Admin():\n    return <p>hi</p>\n"})
        self.assertEqual(app.handle(Request(method="GET", path="/admin")).status, 200)
        self.assertEqual(app.handle(Request(method="GET", path="/admin\n")).status, 404)

    # --- H-39 -----------------------------------------------------------------------------------------------

    def test_h39_personal_responses_are_not_for_shared_caches(self) -> None:
        app = self.app({
            "ui/pages/index.lynpy": 'def ping():\n    return 1\n\n@route("/api/me")\ndef me():\n    return {"a": 1}\n\n' + BUTTON % "ping()",
        })
        page = call(app, "GET", "/")
        self.assertIn("csrf-token", page.body_string)
        self.assertIn("private", page.headers.get("cache-control", ""))
        self.assertEqual(rpc(app, "ping", []).headers.get("cache-control"), "no-store")
        self.assertIn("private", call(app, "GET", "/api/me", {"cookie": "sid=1"}).headers.get("cache-control", ""))
        self.assertNotIn("cache-control", call(app, "GET", "/api/me").headers)

    # --- H-40 -----------------------------------------------------------------------------------------------

    def test_h40_mail_log_lines_cannot_be_forged(self) -> None:
        out = io.StringIO()
        LogDriver(out).deliver(Message(to="a@b.c", from_addr="x@y.z", subject="hi\n[Lyn.Mail] To: forged\x1b[2J"))
        self.assertEqual(out.getvalue().count("\n"), 1)
        self.assertNotIn("\x1b", out.getvalue())

    def test_h40_job_failures_do_not_show_internals_to_visitors(self) -> None:
        def boom(_payload: object, _ctx: object) -> None:
            raise RuntimeError("connect failed: postgres://app:hunter2@db/prod")

        def refused(_payload: object, _ctx: object) -> None:
            raise RpcError("The file has no rows", 422)

        Queue.define("boom", boom, max_attempts=1)
        Queue.define("refused", refused, max_attempts=1)
        Live.channel("job:*", lambda user=None: True)
        a, b = Queue.dispatch("boom"), Queue.dispatch("refused")
        os.environ["LYN_ENV"] = "production"
        Queue.work_all()
        seen = json.dumps([Queue.progress(a), Live.recent_events()])
        self.assertNotIn("hunter2", seen)
        self.assertEqual(Queue.progress(b)["error"], "The file has no rows")
        self.assertIn("hunter2", json.dumps(Queue.failed_jobs()))

    # --- H-43, H-50 ----------------------------------------------------------------------------------------

    def test_h43_install_does_not_write_through_a_symlink(self) -> None:
        d, outside = self.tmp(), os.path.join(self.tmp(), "target.py")
        bundle = json.dumps({"schema": UiKit.SCHEMA, "name": "Box", "source": "def Box():\n    return <p>x</p>\n"})
        os.symlink(outside, os.path.join(d, "Box.lynpy"))
        for overwrite in (False, True):
            with self.assertRaises(UiError):
                UiKit.install(bundle, d, overwrite=overwrite)
            self.assertFalse(os.path.exists(outside))

    def test_h50_demo_folder_leaves_the_import_path(self) -> None:
        before = list(sys.path)
        html = render_demo("Box", "def Box():\n    return <p>boxed</p>\n", "def Demo():\n    return <Box />\n")
        self.assertIn("boxed", html)
        self.assertEqual(sys.path, before)

    # --- H-44 -----------------------------------------------------------------------------------------------

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_h44_exported_csv_cells_are_not_formulas(self) -> None:
        src = admin_mod._ADMIN_CONSOLE_HTML
        fns = [m.group(0) for m in re.finditer(r"^function (?:csvCell|exportCsv)\(.*?^\}$", src, re.M | re.S)]
        rows = [{"=h": '=HYPERLINK("http://evil")', "b": "+1-2", "c": "@x", "d": "-5", "e": -5, "f": "\t=1", "g": "ok"}]
        script = (
            "const schema={items:[]}; const stOf=()=>({result:%s}); const extractRows=x=>x; let out='';\n"
            "globalThis.Blob=class{constructor(p){out=p.join('')}}; URL.createObjectURL=()=>''; URL.revokeObjectURL=()=>{};\n"
            "globalThis.document={createElement:()=>({click(){}})}; globalThis.setTimeout=()=>0;\n%s\nexportCsv('x'); console.log(out);"
        ) % (json.dumps(rows), "\n".join(fns))
        out = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout.strip().split("\n")
        self.assertTrue(out[0].startswith('"\'=h"'), out[0])
        self.assertEqual(out[1], '"\'=HYPERLINK(""http://evil"")","\'+1-2","\'@x","-5","-5","\'\t=1","ok"')

    # --- H-45, H-53: admin console --------------------------------------------------------------------------

    def admin_app(self, **kw: object) -> App:
        Auth.PASSWORD_ITERATIONS, saved = 1000, Auth.PASSWORD_ITERATIONS
        self.addCleanup(setattr, Auth, "PASSWORD_ITERATIONS", saved)
        db = os.path.join(self.tmp(), "app.db")
        Db.connect(db)
        Db.connection().execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT, email TEXT, password TEXT, role TEXT, api_token TEXT)")
        for uid, name, role in ((1, "root", "admin"), (2, "sam", "support"), (3, "rita", "manager")):
            Db.table("users").insert({
                "id": uid, "name": name, "email": f"{name}@x.io", "password": Auth.hash_password("pw"), "role": role, "api_token": "TOKEN" + name,
            })
        Permissions.create_role("Support", "support", permissions=["support.console", "tickets.*"])
        Permissions.create_role("Manager", "manager", permissions=["support.console", "rbac.manage", "tickets.read"])
        app = self.app()
        app.admin(ability="support.console", **kw)
        return app

    def login(self, app: App, who: str, password: str = "pw", ip: str = "127.0.0.1") -> tuple[int, dict[str, str]]:
        res = call(app, "POST", "/_lyn/admin/api/login", ADMIN_HDRS, json.dumps({"email": who, "password": password}), ip=ip)
        cookie = res.headers.get("set-cookie", "").split(";", 1)[0]
        return res.status, {**ADMIN_HDRS, "cookie": cookie}

    def api(self, app: App, hdrs: dict[str, str], method: str, path: str, body: object = None) -> Response:
        return call(app, method, "/_lyn/admin/api/" + path, hdrs, json.dumps(body) if body is not None else b"")

    def test_h45_console_access_does_not_give_every_permission(self) -> None:
        app = self.admin_app()
        _, sam = self.login(app, "sam@x.io")
        self.assertEqual(self.api(app, sam, "GET", "schema").status, 200)
        grab = {"name": "Mine", "slug": "support", "permissions": ["*"]}
        sid = next(r["id"] for r in Permissions.list_roles() if r["slug"] == "support")
        for res in (
            self.api(app, sam, "POST", "rbac/roles", {**grab, "id": sid}),
            self.api(app, sam, "POST", "rbac/roles", grab),
            self.api(app, sam, "POST", "rbac/groups", {"name": "G", "roleIds": [1], "memberIds": ["2"]}),
            self.api(app, sam, "DELETE", "rbac/roles", {"id": 1}),
            self.api(app, sam, "DELETE", "rbac/permissions", {"key": "rbac.manage"}),
            self.api(app, sam, "GET", "rbac"),
            self.api(app, sam, "GET", "rbac/inspect?userId=1"),
        ):
            self.assertEqual(res.status, 403, res.body_string[:200])
        self.assertFalse(Permissions.allowed("*", {"id": 2, "role": "support"}))

    def test_h45_managers_hand_out_only_what_they_hold(self) -> None:
        app = self.admin_app()
        boss = Permissions.create_role("Boss", "boss", permissions=["*"])["id"]
        bosses = Permissions.create_user_group("Bosses", role_ids=[boss], member_ids=["1"])["id"]
        _, rita = self.login(app, "rita@x.io")
        self.assertEqual(self.api(app, rita, "POST", "rbac/roles", {"name": "Reader", "permissions": ["tickets.read"]}).status, 200)
        for res in (
            self.api(app, rita, "POST", "rbac/roles", {"name": "Up", "permissions": ["tickets.*"]}),
            self.api(app, rita, "POST", "rbac/roles", {"name": "Up", "permissions": ["tickets.read|*"]}),
            self.api(app, rita, "POST", "rbac/roles", {"id": boss, "name": "Boss", "permissions": []}),
            self.api(app, rita, "POST", "rbac/groups", {"name": "Up", "roleIds": [boss], "memberIds": ["3"]}),
            self.api(app, rita, "POST", "rbac/groups", {"id": bosses, "name": "B", "roleIds": [], "memberIds": ["3"]}),
            self.api(app, rita, "DELETE", "rbac/groups", {"id": bosses}),
            self.api(app, rita, "DELETE", "rbac/roles", {"id": boss}),
        ):
            self.assertEqual(res.status, 403, res.body_string[:200])
        _, root = self.login(app, "root@x.io")
        self.assertEqual(self.api(app, root, "POST", "rbac/roles", {"name": "Up", "permissions": ["tickets.*"]}).status, 200)

    def test_h45_inspector_shows_no_other_columns(self) -> None:
        app = self.admin_app()
        _, root = self.login(app, "root@x.io")
        res = self.api(app, root, "GET", "rbac/inspect?userId=2&check=tickets.read")
        self.assertNotIn("TOKEN", res.body_string)
        data = json.loads(res.body_string)
        self.assertEqual((data["user"]["email"], data["check"]["allowed"]), ("sam@x.io", True))

    def test_h45_guesses_at_one_account_are_limited_across_addresses(self) -> None:
        app = self.admin_app()
        codes = [self.login(app, "ROOT@x.io" if i % 2 else "root@x.io", "no", ip=f"198.51.100.{i}")[0] for i in range(40)]
        self.assertEqual(codes[0], 401)
        self.assertEqual(codes[-1], 429)
        self.assertEqual(self.login(app, "sam@x.io", ip="198.51.100.200")[0], 200)

    def test_h45_ipv6_addresses_of_one_network_share_a_limit(self) -> None:
        app = self.admin_app()
        codes = [self.login(app, f"u{i}@x.io", "no", ip=f"2001:db8::{i + 1:x}")[0] for i in range(12)]
        self.assertEqual(codes[-1], 429)

    def test_h46_app_wide_cors_does_not_open_the_admin_console(self) -> None:
        app = self.admin_app()
        app.use(Auth.cors_middleware())
        self.assertNotIn("access-control-allow-origin", call(app, "GET", "/_lyn/admin/login", {"host": "localhost"}).headers)
        self.assertIn("access-control-allow-origin", call(app, "GET", "/").headers)

    def test_h53_admin_session_follows_the_account(self) -> None:
        app = self.admin_app()
        _, root = self.login(app, "root@x.io")
        self.assertEqual(self.api(app, root, "GET", "rbac").status, 200)
        Db.table("users").where("id", 1).update({"role": "nobody"})
        self.assertEqual(self.api(app, root, "GET", "rbac").status, 403)
        Db.table("users").where("id", 1).update({"role": "admin", "password": Auth.hash_password("new")})
        self.assertEqual(self.api(app, root, "GET", "rbac").status, 401)
        _, root = self.login(app, "root@x.io", "new")
        self.assertEqual(self.api(app, root, "GET", "rbac").status, 200)
        Db.table("users").where("id", 1).delete()
        self.assertEqual(self.api(app, root, "GET", "rbac").status, 401)

    def test_h53_env_login_ends_when_the_password_changes(self) -> None:
        os.environ["LYN_ADMIN_PASSWORD"] = "first-password"
        app = self.app()
        app.admin()
        status, hdrs = self.login(app, "admin", "first-password")
        self.assertEqual((status, self.api(app, hdrs, "GET", "schema").status), (200, 200))
        os.environ["LYN_ADMIN_PASSWORD"] = "second-password"
        self.assertEqual(self.api(app, hdrs, "GET", "schema").status, 401)

    def test_h53_dev_login_token_is_worth_nothing_in_production(self) -> None:
        self.admin_app()
        app = self.app(hot_reload=True)
        app.hot(True)
        res = call(app, "POST", "/_lyn/admin/api/dev-login", ADMIN_HDRS, json.dumps({"id": 1}))
        self.assertEqual(res.status, 200, res.body_string)
        token = res.headers["set-cookie"].split(";", 1)[0].split("=", 1)[1]
        self.assertEqual(AdminPanel.decode_session(token)["email"], "root@x.io")
        Auth.set_secret(Auth.secret())
        os.environ["LYN_ENV"] = "production"
        self.assertIsNone(AdminPanel.decode_session(token))

    def test_h53_all_sessions_of_a_user_can_be_ended(self) -> None:
        a, b = Auth.encode_session({"id": 7}), Auth.encode_session({"id": 8})
        Auth.revoke_user_sessions(7)
        self.assertIsNone(Auth.decode_session(a))
        self.assertEqual(Auth.decode_session(b)["id"], 8)
        self.assertEqual(Auth.decode_session(Auth.encode_session({"id": 7}))["id"], 7)

    def test_h53_role_taken_away_elsewhere_stops_working(self) -> None:
        self.admin_app()
        user = {"id": 2, "role": "support"}
        app = self.app({"ui/pages/index.lynpy": '@route("/t")\n@permission("tickets.read")\ndef t():\n    return 1\n\n' + INDEX},
                       auth_resolver=lambda _r: user)
        self.assertEqual(call(app, "GET", "/t").status, 200)
        # As another worker process would: straight in the database, with no clear_cache() here
        Db.table(Permissions.TABLE_ROLE_PERMISSIONS).delete()
        self.assertEqual(call(app, "GET", "/t").status, 403)

    # --- H-47 -----------------------------------------------------------------------------------------------

    def test_h47_flush_keeps_logged_out_sessions_out(self) -> None:
        for store in (MemoryStore(), FileStore(self.tmp())):
            Cache.use(store)
            tok = Auth.encode_session({"id": 1})
            Auth.revoke_session(tok)
            Cache.put("other", 1)
            Cache.flush()
            self.assertIsNone(Cache.get("other"))
            self.assertIsNone(Auth.decode_session(tok), type(store).__name__)

    def test_h47_file_store_counts_across_processes(self) -> None:
        d = self.tmp()
        _in_processes(
            "import sys\nfrom lyn.cache import FileStore\ns = FileStore(sys.argv[1])\nfor _ in range(200): s.increment('n')", d
        )
        self.assertEqual(FileStore(d).get("n"), 800)

    def test_h47_file_store_readers_never_see_half_a_write(self) -> None:
        store, stop, missing = FileStore(self.tmp()), threading.Event(), []
        store.put("k", "v" * 200_000)

        def write() -> None:
            while not stop.is_set():
                store.put("k", "v" * 200_000)

        t = threading.Thread(target=write)
        t.start()
        try:
            for _ in range(400):
                if store.get("k") is None:
                    missing.append(1)
        finally:
            stop.set()
            t.join()
        self.assertEqual(missing, [])

    def test_h47_add_lets_exactly_one_caller_through(self) -> None:
        for store in (MemoryStore(), FileStore(self.tmp())):
            with ThreadPoolExecutor(16) as pool:
                won = list(pool.map(lambda _i: store.add("once", 1, ttl=60), range(64)))
            self.assertEqual(won.count(True), 1)
            self.assertTrue(store.add("short", 1, ttl=0.01))
            time.sleep(0.03)
            self.assertTrue(store.add("short", 1, ttl=1))

    def test_h47_memory_store_drops_expired_entries(self) -> None:
        store = MemoryStore()
        for i in range(3000):
            store.put(f"k{i}", 1, ttl=0.001)
        time.sleep(0.01)
        store._next_prune = 0.0
        store.put("x", 1)
        self.assertLess(len(store._data), 10)

    def test_h47_mesh_call_cannot_be_replayed_to_another_process(self) -> None:
        Cache.use(FileStore(self.tmp()))
        Service.set_secret("s" * 40)
        body = json.dumps({"fn": "f", "args": [], "ts": int(time.time()), "nonce": "n1"}).encode()
        sig = Service.sign(body, "s" * 40)
        self.assertEqual(Service.verify_request(body, sig)["fn"], "f")
        Service._seen_nonces = {}  # another worker process
        with self.assertRaises(RpcError):
            Service.verify_request(body, sig)

    def test_h47_redis_answer_cut_short_is_an_error(self) -> None:
        for cut in (b"", b"$5\r\nab", b"+O"):
            with self.assertRaises(ConnectionError):
                RedisStore._read_resp(io.BytesIO(cut))

    def test_h47_redis_short_ttl_is_not_forever(self) -> None:
        sent: list[tuple[str, ...]] = []
        store = RedisStore()
        with patch.object(store, "command", side_effect=lambda *p: sent.append(p) or 1):
            store.put("k", 1, ttl=0.5)
            store.put("k", 1, ttl=0)
            store.increment("k", ttl=0.5)
        self.assertEqual(sent[0], ("SET", "lyn:k", "1", "PX", "500"))
        self.assertEqual(sent[1], ("DEL", "lyn:k"))
        self.assertEqual(sent[3], ("PEXPIRE", "lyn:k", "500"))

    def test_h47_each_job_runs_once_across_processes(self) -> None:
        d, log = self.tmp(), os.path.join(self.tmp(), "log")
        mgr = QueueManager(d)
        for i in range(40):
            mgr.dispatch("j", i)
        _in_processes(
            "import sys, time\nfrom lyn.queue import QueueManager\nm = QueueManager(sys.argv[1])\n"
            "def run(p, ctx):\n    open(sys.argv[2], 'a').write(f'{p}\\n'); time.sleep(0.002)\n"
            "m.define('j', run)\nm.work_all()",
            d, log,
        )
        with open(log, encoding="utf-8") as fh:
            self.assertEqual(sorted(int(x) for x in fh), list(range(40)))
        # The process that dispatched them sees the result
        self.assertEqual(mgr.stats()["completed"], 40)

    def test_h47_unique_key_holds_across_processes(self) -> None:
        d = self.tmp()
        a, b = QueueManager(d), QueueManager(d)
        self.assertEqual(a.dispatch("pay", 1, unique_key="o1"), b.dispatch("pay", 1, unique_key="o1"))
        ids = _in_processes(
            "import sys\nfrom lyn.queue import QueueManager\nprint(QueueManager(sys.argv[1]).dispatch('pay', 1, unique_key='o2'))", d
        )
        self.assertEqual(len(set(ids)), 1)

    def test_h47_a_short_limit_does_not_reset_a_long_one(self) -> None:
        rl, req = RateLimiter(), SimpleNamespace(client_ip="192.0.2.1")
        day, minute = SimpleNamespace(max=1, per=86_400), SimpleNamespace(max=10_000, per=60)
        now = time.monotonic()
        with patch("lyn.runtime.server_registry.time.monotonic", side_effect=lambda: now):
            rl.hit("daily", day, req)
            now += 7200
            for _ in range(1000):
                rl.hit("often", minute, req)
            with self.assertRaises(RpcError):
                rl.hit("daily", day, req)

    # --- H-48 -----------------------------------------------------------------------------------------------

    def test_h48_props_no_browser_code_reads_stay_on_the_server(self) -> None:
        app = self.app({
            "ui/Card.lynpy": (
                "def Card(user, step, secret_note=''):\n    n = state(0)\n    label = user['name']\n"
                "    return (<div><b>{label}</b><button onClick={lambda: (n := n + step)}>{n}</button></div>)\n"
            ),
            "ui/pages/index.lynpy": (
                "def Index():\n    u = {'name': 'Ann', 'password': 'SECRETHASH'}\n"
                "    return <main><Card user={u} step={5} secret_note={'PRIVATE'} /></main>\n"
            ),
        })
        html = call(app, "GET", "/").body_string
        self.assertIn("Ann", html)
        state = re.search(r'data-pe-state="[^"]*">(.*?)</script>', html)
        self.assertIsNotNone(state, html)
        self.assertEqual(json.loads(state.group(1))["props"], {"step": 5})
        self.assertNotIn("SECRETHASH", html)
        self.assertNotIn("PRIVATE", html)

    # --- H-49 -----------------------------------------------------------------------------------------------

    def test_h49_numbers_that_are_not_numbers(self) -> None:
        app = self.app({"ui/pages/index.lynpy": (
            "def pay(amount: float):\n    return 'low' if amount < 10 else 'other'\n\n"
            '@route("/pay")\ndef pay_route(amount: float):\n    return {"t": type(amount).__name__}\n\n' + BUTTON % "pay(1.5)"
        )})
        for raw in ("NaN", "Infinity", "1e999"):
            body = '{"fn": "pay", "args": [%s]}' % raw
            res = call(app, "POST", "/_lyn/rpc", {"content-type": "application/json", "x-lyn-rpc": "1"}, body)
            self.assertEqual(res.status, 400, raw)
        self.assertNotIn("other", rpc(app, "pay", ["nan"]).body_string)
        self.assertEqual(json.loads(call(app, "GET", "/pay?amount=nan").body_string)["t"], "str")

    def test_h49_rules_check_the_type_they_are_given(self) -> None:
        for rule, value in {
            "numeric|min:1|max:10": float("nan"),
            "email": ["a@b.c"],
            "integer": "12\n",
            "integer|max:10": 10**400,
            "required|max:2": [1, 2, 3],
        }.items():
            with self.assertRaises(ValidationError, msg=rule):
                validate({"v": value}, {"v": rule})
        with self.assertRaises(ValidationError):
            validate({"v": "a@b.c\n"}, {"v": "email"})
        validate({"v": "ann.o+x@mail.example"}, {"v": "required|email"})

    def test_live_guard_that_fails_denies(self) -> None:
        def guard(user: object, channel: str = "lobby") -> bool:
            if channel != "lobby":
                raise LookupError(channel)
            return True

        Live.channel("room:*", guard)
        self.assertFalse(Live.authorized("room:7", user={"id": 1}))

    # --- Mesh secret (left open in round 1), H-52 -----------------------------------------------------------

    def test_short_mesh_secret_is_refused_in_production(self) -> None:
        os.environ["LYN_ENV"] = "production"
        Service.set_secret("short")
        body = json.dumps({"fn": "f", "args": [], "ts": int(time.time()), "nonce": "n"}).encode()
        with self.assertRaises(Exception) as ctx:
            Service.verify_request(body, Service.sign(body, "short"))
        self.assertIn("32 bytes", str(ctx.exception))
        Service.register("s", "http://127.0.0.1:1", secret="short")
        with self.assertRaises(Service.Error) as ctx2:
            Service.call("s", "f")
        self.assertIn("32 bytes", str(ctx2.exception))

    def test_h52_everything_installs_below_lyn(self) -> None:
        with open(os.path.join(REPO, "pyproject.toml"), encoding="utf-8") as fh:
            text = fh.read()
        self.assertNotIn("../", text)
        listed = set(re.findall(r'^    "(lyn[\w.]*)",$', text, re.M))
        found = {
            os.path.relpath(d, REPO).replace(os.sep, ".")
            for d, _dirs, files in os.walk(os.path.join(REPO, "lyn"))
            if "__init__.py" in files
        }
        self.assertEqual(listed, found | {"lyn.runtime.dist"})

    def test_h52_ci_actions_are_pinned_to_commits(self) -> None:
        folder = os.path.join(REPO, ".github", "workflows")
        for fn in os.listdir(folder):
            with open(os.path.join(folder, fn), encoding="utf-8") as fh:
                for ref in re.findall(r"uses:\s*(\S+)", fh.read()):
                    self.assertRegex(ref, r"@[0-9a-f]{40}\Z")


if __name__ == "__main__":
    unittest.main()
