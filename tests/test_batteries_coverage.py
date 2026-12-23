"""Comprehensive coverage tests for Lyn batteries: db, cache, auth, storage, queue, service, config, schedule, events, mail, env."""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.server
import io
import json
import os
import socket
import sqlite3
import tempfile
import threading
import time
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from lyn import (
    Auth,
    Cache,
    Config,
    Db,
    Env,
    Events,
    Mail,
    Queue,
    Request,
    Response,
    Schedule,
    Service,
    Storage,
)
from lyn.cache import FileStore, MemoryStore, RedisStore
from lyn.db import Connection, DbError, Model
from lyn.errors import LynError, RpcError
from lyn.mail import ArrayDriver, Message, SmtpDriver, _is_loopback
from lyn.queue import QueueManager
from lyn.service import ServiceError
from lyn.storage import LocalDisk, S3Disk


class _MockHttpHandler(http.server.BaseHTTPRequestHandler):
    routes: dict[tuple[str, str], tuple[int, bytes, str]] = {}

    def _respond(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        if length > 0:
            self.rfile.read(length)
        path_only = self.path.split("?", 1)[0]
        status, body, ctype = self.routes.get((self.command, path_only), (404, b"not found", "text/plain"))
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = _respond
    do_PUT = _respond
    do_POST = _respond
    do_DELETE = _respond

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        pass


class _MiniRedisServer:
    """Tiny loopback RESP2 server for testing RedisStore cleanly with zero external deps."""

    def __init__(self, responses: list[bytes]) -> None:
        self._responses = list(responses)
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self.port = self._sock.getsockname()[1]
        self._sock.listen(5)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def _serve(self) -> None:
        self._sock.settimeout(0.2)
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                rf = conn.makefile("rb")
                while self._responses:
                    hdr = rf.readline()
                    if not hdr or not hdr.startswith(b"*"):
                        break
                    argc = int(hdr[1:].strip())
                    for _ in range(argc):
                        l_line = rf.readline()
                        n = int(l_line[1:].strip())
                        rf.read(n + 2)
                    conn.sendall(self._responses.pop(0))

    def stop(self) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=2)


class DbCoverageTest(unittest.TestCase):
    def setUp(self) -> None:
        Db.reset()

    def tearDown(self) -> None:
        Db.reset()

    def test_native_dbapi_adapter_queries_transactions_and_errors(self) -> None:
        # Without connection
        with self.assertRaises(DbError):
            Db.connection("missing")
        self.assertFalse(Db.has_table("users"))
        self.assertEqual(Db.columns("users"), [])

        # Native DB-API 2.0 connection (wrapping sqlite3 directly)
        raw = sqlite3.connect(":memory:", check_same_thread=False)
        conn = Db.connect(native=raw, name="native_db")
        try:
            self.assertFalse(conn.has_table("!!!"))
            self.assertEqual(conn.columns("!!!"), [])
            self.assertFalse(conn.has_table("items"))
            self.assertEqual(conn.columns("items"), [])

            conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, score INTEGER)")
            self.assertTrue(conn.has_table("items"))
            cols = conn.columns("items")
            self.assertEqual([c["name"] for c in cols], ["id", "name", "score"])

            conn.table("items").insert({"name": "a", "score": 10})
            conn.table("items").insert({"name": "b", "score": 20})
            conn.table("items").insert({"name": "c", "score": 30})

            rows = (
                conn.table("items")
                .select(["id", "name"], "score")
                .where("score", ">", 10)
                .where("name", "=", "b")
                .limit(10)
                .offset(0)
                .get()
            )
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["name"], "b")
            with self.assertRaises(DbError):  # an unknown operator is a mistake, not "="
                conn.table("items").where("name", "INVALID_OP", "b")
            self.assertEqual(conn.table("items").where_in("id", []).get(), [])
            self.assertEqual(conn.table("items").where("id", 1).delete(), 1)

            # Native transaction + nested transaction
            with conn.transaction():
                with conn.transaction():
                    conn.table("items").insert({"name": "tx_ok", "score": 99})
            self.assertEqual(conn.table("items").where("name", "tx_ok").count(), 1)
        finally:
            raw.close()

        # SQLite transaction commit & rollback error tolerance + Model edge cases + Db error tolerance
        sconn = Db.connect(":memory:")
        sconn.execute("CREATE TABLE widgets (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT)")
        with sconn.transaction(immediate=True):
            sconn.table("widgets").insert({"title": "w1"})
        self.assertEqual(sconn.table("widgets").count(), 1)

        # Simulate ROLLBACK failing inside sqlite transaction error path
        fake_sqlite = MagicMock()
        fake_sqlite.isolation_level = ""
        fake_sqlite.execute.side_effect = [None, RuntimeError("rollback boom")]
        sconn._conn = fake_sqlite
        with self.assertRaises(ValueError):
            with sconn.transaction():
                raise ValueError("inner fail")
        sconn._conn = None

        # Model edge cases
        class Widget(Model):
            table_name = "widgets"
            live_channel = "widgets_ch"
            fillable = ("title",)

        sconn.execute("CREATE TABLE IF NOT EXISTS widgets (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT)")
        Widget.create({"title": "hello"})
        self.assertEqual(Widget.where("title", "hello").count(), 1)
        with self.assertRaises(DbError):
            Widget._assignable("not-a-dict")  # type: ignore[arg-type]
        with self.assertRaises(DbError):
            Widget._assignable({"!!!": "bad"})

        # A database that can't be reached is an error, not a table that isn't there
        for ask in (Db.has_table, Db.columns):
            with patch.object(Db, "connection", side_effect=RuntimeError("boom")), self.assertRaises(RuntimeError):
                ask("widgets")
        # Db.reset() goes on when a connection can't be closed
        broken = MagicMock()
        broken.close.side_effect = RuntimeError("close boom")
        Db._connections["broken"] = broken
        Db.reset()


class CacheCoverageTest(unittest.TestCase):
    def tearDown(self) -> None:
        Cache.reset()

    def test_memory_file_and_cache_facade(self) -> None:
        Cache._store = None
        self.assertIsInstance(Cache.store(), MemoryStore)
        Cache.put("a", 1, ttl=-1)
        self.assertIsNone(Cache.get("a"))
        Cache.put("b", 2)
        self.assertEqual(Cache.remember("b", lambda: 99), 2)
        self.assertTrue(Cache.flush())
        self.assertIsNone(Cache.get("b"))

        with tempfile.TemporaryDirectory() as tmp:
            fs = FileStore(tmp)
            Cache.use(fs)
            fs.put("exp", "v", ttl=-1)
            self.assertIsNone(fs.get("exp"))
            # OSError during remove on expired file
            fs.put("exp2", "v", ttl=-1)
            with patch("os.remove", side_effect=OSError("locked")):
                self.assertIsNone(fs.get("exp2"))
            # Corrupt cache file
            bad_path = fs._file_for("corrupt")
            with open(bad_path, "w", encoding="utf-8") as fh:
                fh.write("{not json")
            self.assertIsNone(fs.get("corrupt"))

            self.assertEqual(fs.remember("rem", lambda: "computed"), "computed")
            self.assertEqual(fs.remember("rem", lambda: "other"), "computed")
            self.assertEqual(fs.increment("cnt", 3), 3)
            self.assertEqual(fs.increment("cnt", 2), 5)
            self.assertTrue(fs.forget("cnt"))
            self.assertIsNone(fs.get("cnt"))
            fs.put("keep", 1)
            with patch("os.remove", side_effect=OSError("locked")):
                self.assertTrue(fs.flush())
            self.assertTrue(fs.flush())

    def test_redis_store_against_local_resp2_server(self) -> None:
        responses = [
            # get(None) with AUTH
            b"+OK\r\n",
            b"$-1\r\n",
            # get(raw non-json) with AUTH
            b"+OK\r\n",
            b"$5\r\nplain\r\n",
            # put with ttl (SETEX)
            b"+OK\r\n",
            b"+OK\r\n",
            # remember miss -> get None, then put
            b"+OK\r\n",
            b"$-1\r\n",
            b"+OK\r\n",
            b"+OK\r\n",
            # remember hit -> get JSON
            b"+OK\r\n",
            b"$4\r\n\"hi\"\r\n",
            # increment with ttl -> INCRBY then EXPIRE
            b"+OK\r\n",
            b":5\r\n",
            b"+OK\r\n",
            b":1\r\n",
            # forget -> DEL
            b"+OK\r\n",
            b":1\r\n",
        ]
        srv = _MiniRedisServer(responses)
        srv.start()
        try:
            rs = RedisStore(host="127.0.0.1", port=srv.port, password="pw")
            self.assertIsNone(rs.get("missing"))
            self.assertEqual(rs.get("raw"), "plain")
            self.assertEqual(rs.put("k", {"a": 1}, ttl=60), {"a": 1})
            self.assertEqual(rs.remember("r", lambda: "hi"), "hi")
            self.assertEqual(rs.remember("r", lambda: "never"), "hi")
            self.assertEqual(rs.increment("n", 5, ttl=30), 5)
            self.assertTrue(rs.forget("k"))
        finally:
            srv.stop()

        # Direct _read_resp edge cases: EOF, error, null bulk, array, null array, unknown prefix
        for cut in (b"", b"$5\r\nab", b"+O"):
            with self.assertRaises(ConnectionError):
                RedisStore._read_resp(io.BytesIO(cut))
        with self.assertRaises(RuntimeError):
            RedisStore._read_resp(io.BytesIO(b"-ERR bad\r\n"))
        self.assertIsNone(RedisStore._read_resp(io.BytesIO(b"$-1\r\n")))
        self.assertIsNone(RedisStore._read_resp(io.BytesIO(b"*-1\r\n")))
        self.assertEqual(RedisStore._read_resp(io.BytesIO(b"*2\r\n+A\r\n:7\r\n")), ["A", 7])
        self.assertEqual(RedisStore._read_resp(io.BytesIO(b"?weird\r\n")), "weird")


class AuthCoverageTest(unittest.TestCase):
    def setUp(self) -> None:
        Auth.reset()
        Db.reset()
        Auth.set_secret("auth-coverage-secret")

    def tearDown(self) -> None:
        Auth.reset()
        Db.reset()

    def test_auth_lifecycle_passwords_sessions_csrf_oauth_and_middlewares(self) -> None:
        self.assertTrue(Auth.guest())
        self.assertFalse(Auth.check())
        Auth.set_user({"id": 1, "name": "A"})
        self.assertTrue(Auth.check())
        self.assertFalse(Auth.guest())

        tok = Auth.push_request_user({"id": 2})
        try:
            Auth.logout()
            self.assertIsNone(Auth.user())
        finally:
            Auth.pop_request_user(tok)

        # can() edge cases
        self.assertFalse(Auth.can("edit", user=None))
        self.assertFalse(Auth.can("edit", "extra_arg", user={"id": 1}))

        # impersonatable_accounts without DB and on DB error
        self.assertEqual(Auth.impersonatable_accounts(), [])
        Db.connect(":memory:")
        Db.connection().execute("CREATE TABLE users (id INTEGER PRIMARY KEY, email TEXT)")
        with patch.object(Db, "table", side_effect=RuntimeError("boom")), self.assertRaises(RuntimeError):
            Auth.impersonatable_accounts()

        # _clear_permissions_cache error swallowed
        with patch("lyn.permissions.Permissions.clear_cache", side_effect=RuntimeError("boom")):
            Auth._clear_permissions_cache()

        # verify_password & needs_rehash edge cases
        self.assertFalse(Auth.verify_password("pw", "badformat"))
        self.assertFalse(Auth.verify_password("pw", "pbkdf2$notint$salt$hex"))
        self.assertTrue(Auth.needs_rehash("badformat"))
        self.assertTrue(Auth.needs_rehash("pbkdf2$notint$salt$hex"))

        # decode_session edge cases
        self.assertIsNone(Auth.decode_session(""))
        self.assertIsNone(Auth.decode_session("nodot"))
        self.assertIsNone(Auth.decode_session(".sig"))
        self.assertIsNone(Auth.decode_session(Auth.encode_session({"id": 1}, ttl=-5)))
        bad_b64 = "!!!"
        bad_sig = hmac.new(Auth.derived_key("session"), bad_b64.encode("ascii"), hashlib.sha256).hexdigest()
        self.assertIsNone(Auth.decode_session(f"{bad_b64}.{bad_sig}"))
        with patch.object(Auth, "derived_key", side_effect=LynError("fail")):
            with self.assertRaises(LynError):
                Auth.decode_session("a.b")

        # CSRF & OAuth state
        csrf = Auth.generate_csrf_token()
        self.assertTrue(Auth.verify_csrf(csrf, csrf))
        self.assertFalse(Auth.verify_csrf(None, csrf))
        self.assertFalse(Auth.verify_csrf(csrf, ""))
        url = Auth.oauth_authorize_url(
            endpoint="https://idp.test/auth",
            client_id="cid",
            redirect_uri="https://app.test/cb",
            state="st123",
            code_challenge="ch456",
        )
        self.assertIn("state=st123", url)
        self.assertIn("code_challenge=ch456", url)

        # security_headers_middleware & cors_middleware
        sec_mw = Auth.security_headers_middleware()
        res = sec_mw(Request.build(path="/"), lambda _r: Response.text("ok"))
        self.assertEqual(res.headers["x-content-type-options"], "nosniff")
        self.assertEqual(res.headers["x-frame-options"], "SAMEORIGIN")

        cors_mw = Auth.cors_middleware(origin="https://client.test")
        opt_res = cors_mw(Request.build(method="OPTIONS", path="/api"), lambda _r: Response.text("no"))
        self.assertEqual(opt_res.status, 204)
        self.assertEqual(opt_res.headers["access-control-allow-origin"], "https://client.test")
        get_res = cors_mw(Request.build(method="GET", path="/api"), lambda _r: Response.text("ok"))
        self.assertEqual(get_res.headers["access-control-allow-origin"], "https://client.test")


class StorageQueueServiceMiscCoverageTest(unittest.TestCase):
    def setUp(self) -> None:
        Storage.reset()
        Queue.reset()
        Service.reset()
        Schedule.reset()
        Events.reset()
        Mail.reset()

    def tearDown(self) -> None:
        Storage.reset()
        Queue.reset()
        Service.reset()
        Schedule.reset()
        Events.reset()
        Mail.reset()

    def test_storage_local_and_s3_disk(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            disk = LocalDisk(root=tmp, secret="s1")
            # put UploadedFile-like object with .content bytes and str
            disk.put("a.bin", SimpleNamespace(content=b"bin-data"))
            disk.put("b.txt", "hello-text")
            self.assertEqual(disk.get("a.bin"), b"bin-data")
            self.assertEqual(disk.get("b.txt"), b"hello-text")
            self.assertIsNone(disk.get("missing.txt"))
            self.assertEqual(disk.list("nonexistent"), [])
            self.assertFalse(disk.verify_signed_url("a.bin", "not-an-int", "sig"))
            self.assertFalse(disk.verify_signed_url("a.bin", int(time.time()) - 10, "sig"))
            # Escape check when abspath doesn't start with root
            with patch("os.path.abspath", return_value="/completely/outside"):
                with self.assertRaises(ValueError):
                    disk._safe_path("ok.txt")

        # Storage registry missing disk
        with self.assertRaises(KeyError):
            Storage.disk("missing")

        # S3Disk against local loopback HTTP server
        class S3Handler(_MockHttpHandler):
            routes = {
                ("PUT", "/bkt/ok.txt"): (200, b"", "text/plain"),
                ("GET", "/bkt/ok.txt"): (200, b"s3-content", "application/octet-stream"),
                ("GET", "/bkt/missing.txt"): (404, b"nope", "text/plain"),
                ("GET", "/bkt/err.txt"): (500, b"boom", "text/plain"),
                ("DELETE", "/bkt/ok.txt"): (204, b"", "text/plain"),
                ("DELETE", "/bkt/missing.txt"): (404, b"", "text/plain"),
                ("DELETE", "/bkt/err.txt"): (500, b"", "text/plain"),
            }

        srv = http.server.HTTPServer(("127.0.0.1", 0), S3Handler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            s3 = S3Disk(
                bucket="bkt",
                access_key="ak",
                secret_key="sk",
                region="us-east-1",
                endpoint=f"http://127.0.0.1:{port}",
            )
            Storage.register("s3", s3)
            self.assertIs(Storage.disk("s3"), s3)
            self.assertEqual(s3.put("ok.txt", "data"), "ok.txt")
            self.assertEqual(s3.get("ok.txt"), b"s3-content")
            self.assertIsNone(s3.get("missing.txt"))
            with self.assertRaises(RuntimeError):
                s3.get("err.txt")
            self.assertTrue(s3.delete("ok.txt"))
            self.assertTrue(s3.delete("missing.txt"))
            self.assertFalse(s3.delete("err.txt"))

            # Non-2xx PUT response
            fake_res = MagicMock()
            fake_res.status = 300
            fake_res.__enter__.return_value = fake_res
            with patch("urllib.request.urlopen", return_value=fake_res):
                with self.assertRaises(RuntimeError):
                    s3.put("ok.txt", b"x")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_queue_persistence_retries_decorator_and_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # Write a valid job file and a corrupt job file to test _load_persisted
            with open(os.path.join(tmp, "job_bad.json"), "w", encoding="utf-8") as fh:
                fh.write("{corrupt")
            with open(os.path.join(tmp, "job_1.json"), "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "id": "job_1",
                        "name": "quiet",
                        "payload": {},
                        "status": "queued",
                        "percent": 0,
                        "message": "Queued",
                        "attempts": 0,
                        "max_attempts": 2,
                        "available_at": 0,
                        "created_at": 0,
                        "unique_key": None,
                        "error": None,
                        "result": None,
                    },
                    fh,
                )

            qm = Queue.use_directory(tmp)
            self.assertIsNone(qm.update_progress("missing", percent=10))
            self.assertIsNone(Queue.progress("missing"))

            @Queue.define("quiet", max_attempts=2)
            def quiet_job(payload, ctx):
                return "done"

            ran = Queue.work_next()
            self.assertIsNotNone(ran)
            self.assertEqual(ran["message"], "Completed")  # type: ignore[index]

            # Update progress with extra
            jid = Queue.dispatch("flaky", {"x": 1}, max_attempts=2)
            up = qm.update_progress(jid, percent=50, extra={"step": "half"})
            self.assertEqual(up["extra"], {"step": "half"})  # type: ignore[index]

            # Unregistered handler triggers retry backoff (attempts < max_attempts)
            failed_once = Queue.work_next()
            self.assertEqual(failed_once["status"], "queued")  # type: ignore[index]

    
    def test_service_mesh_verification_and_http_errors(self) -> None:
        self.assertFalse(Service.verify_signature(b"{}", None, "sec"))
        self.assertFalse(Service.verify_signature(b"{}", "sig", None))

        # identity variants
        self.assertEqual(Service.identity(SimpleNamespace(to_dict=lambda: {"id": 5, "role": "a"})), {"id": 5, "role": "a"})
        self.assertEqual(Service.identity(SimpleNamespace(id=7)), {"id": 7})
        self.assertIsNone(Service.identity(SimpleNamespace(other=1)))

        Service.set_secret("mesh-secret")
        # Invalid JSON body
        bad_json = b"not-json"
        with self.assertRaises(RpcError):
            Service.verify_request(bad_json, Service.sign(bad_json, "mesh-secret"))
        # Non-dict JSON body
        list_body = b"[1, 2]"
        with self.assertRaises(RpcError):
            Service.verify_request(list_body, Service.sign(list_body, "mesh-secret"))
        # Missing nonce
        no_nonce = json.dumps({"ts": time.time(), "nonce": ""}).encode()
        with self.assertRaises(RpcError):
            Service.verify_request(no_nonce, Service.sign(no_nonce, "mesh-secret"))
        # Expired seen nonce purge
        Service._seen_nonces["old_n"] = time.time() - 10
        ok_body = json.dumps({"ts": time.time(), "nonce": "fresh_n"}).encode()
        Service.verify_request(ok_body, Service.sign(ok_body, "mesh-secret"))
        self.assertNotIn("old_n", Service._seen_nonces)

        # Unknown service
        with self.assertRaises(ServiceError):
            Service.call("unknown_svc", "fn")

        # HTTP responses: ok=False, 500 JSON error, 502 plain text error
        class SvcHandler(_MockHttpHandler):
            routes = {
                ("POST", "/ok_false"): (200, b'{"ok": false, "error": "logical fail"}', "application/json"),
                ("POST", "/err_json"): (500, b'{"error": "server crashed"}', "application/json"),
                ("POST", "/err_plain"): (502, b"Bad Gateway", "text/plain"),
            }

        srv = http.server.HTTPServer(("127.0.0.1", 0), SvcHandler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            Service.register("s1", f"http://127.0.0.1:{port}", secret="sec", rpc_path="/ok_false")
            with self.assertRaises(ServiceError) as ctx1:
                Service.call("s1", "do_x")
            self.assertIn("logical fail", str(ctx1.exception))

            Service.register("s2", f"http://127.0.0.1:{port}", secret="sec", rpc_path="/err_json")
            with self.assertRaises(ServiceError) as ctx2:
                Service.call("s2", "do_x")
            self.assertIn("server crashed", str(ctx2.exception))

            Service.register("s3", f"http://127.0.0.1:{port}", secret="sec", rpc_path="/err_plain")
            with self.assertRaises(ServiceError) as ctx3:
                Service.call("s3", "do_x")
            self.assertIn("HTTP 502", str(ctx3.exception))
        finally:
            srv.shutdown()
            srv.server_close()

    def test_config_schedule_events_mail_and_env(self) -> None:
        # Config.load_file from direct file path with all keys + pages=False + dict sources
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "lyn.json")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "sources": {"ui": True, "shared": True},
                        "pages": False,
                        "rpc_path": "/r",
                        "live_path": "/l",
                        "assets_path": "/a",
                        "studio_path": "/s",
                        "studio_hosts": ["dev.local"],
                        "debug": True,
                        "max_body_bytes": 1024,
                    },
                    fh,
                )
            cfg = Config.load_file(cfg_path)
            self.assertEqual(cfg.sources, ["ui", "shared"])
            self.assertIsNone(cfg.pages_path)
            self.assertEqual(cfg.rpc_path, "/r")
            self.assertEqual(cfg.live_path, "/l")
            self.assertEqual(cfg.assets_path, "/a")
            self.assertEqual(cfg.studio_path, "/s")
            self.assertEqual(cfg.studio_hosts, ["dev.local"])
            self.assertTrue(cfg.debug_enabled())
            self.assertEqual(cfg.max_body_bytes, 1024)

        # Schedule decorators & helpers
        hits: list[str] = []

        @Schedule.cron("custom", "0 12 * * *")
        def t_custom():
            hits.append("custom")

        Schedule.every_five_minutes("five", lambda: hits.append("five"))
        Schedule.hourly("hour", lambda: hits.append("hour"), minute=0)
        Schedule.weekly("week", day=0, hhmm="12:00", fn=lambda: hits.append("week"))
        self.assertEqual(len(Schedule.tasks()), 4)
        self.assertFalse(Schedule.matches("bad cron"))
        # Sunday 2026-01-04 12:00
        ran = Schedule.run_due(datetime(2026, 1, 4, 12, 0))
        self.assertEqual(set(ran), {"custom", "five", "hour", "week"})

        # Events decorator forms
        ev_hits: list[str] = []

        @Events.on("user.created")
        def on_user(p):
            ev_hits.append(f"on:{p['id']}")

        @Events.once("user.created")
        def once_user(p):
            ev_hits.append(f"once:{p['id']}")

        Events.emit("user.created", {"id": 1})
        Events.emit("user.created", {"id": 2})
        self.assertEqual(ev_hits, ["on:1", "once:1", "on:2"])

        # Mail helpers & SmtpDriver html/text/headers
        self.assertTrue(_is_loopback("localhost"))
        Mail._driver = None
        drv = Mail.driver()
        self.assertIsInstance(drv, ArrayDriver)
        Mail.deliver(to="a@b.com", subject="hi", text="t")
        drv.clear()
        self.assertEqual(drv.sent, [])

        fake_smtp = MagicMock()
        fake_smtp.__enter__.return_value = fake_smtp
        with patch("smtplib.SMTP", return_value=fake_smtp):
            sd = SmtpDriver(host="127.0.0.1", port=1025)
            sd.deliver(Message(to="u@x.com", from_addr="a@x.com", subject="both", html="<b>h</b>", text="t", headers={"X-Tag": "1"}))
            sd.deliver(Message(to="u@x.com", from_addr="a@x.com", subject="html", html="<b>h</b>"))
        self.assertEqual(fake_smtp.send_message.call_count, 2)

        # Env edge cases
        self.assertEqual(Env.load("/nonexistent/.env.file"), {})
        with tempfile.TemporaryDirectory() as tmp:
            env_path = os.path.join(tmp, ".env")
            with open(env_path, "w", encoding="utf-8") as fh:
                fh.write("# comment\nINVALID_LINE\n=emptykey\nLYN_TEST_FLOAT=3.25\n")
            loaded = Env.load(env_path, overwrite=True)
            self.assertEqual(loaded, {"LYN_TEST_FLOAT": "3.25"})
            self.assertAlmostEqual(Env.float("LYN_TEST_FLOAT", 0.0), 3.25)
            os.environ.pop("LYN_TEST_FLOAT", None)
        self.assertTrue(Env.bool("LYN_DEFINITELY_MISSING_BOOL_KEY", True))


if __name__ == "__main__":
    unittest.main()
