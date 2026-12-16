"""Full-stack zero-dependency batteries test suite: Env, Db, Cache, Queue, Schedule, Storage, Mail, Auth, Events, Service."""

from __future__ import annotations

import io
import os
import socket
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone

from lyn import (
    App,
    Auth,
    Cache,
    Db,
    DevServer,
    Env,
    Events,
    Live,
    Mail,
    Project,
    Queue,
    Schedule,
    Service,
    Storage,
)
from lyn.http.request import Request
from lyn.http.response import Response


class BatteriesTest(unittest.TestCase):
    def setUp(self) -> None:
        Db.reset()
        Cache.reset()
        Queue.reset()
        Schedule.reset()
        Storage.reset()
        Mail.reset()
        Events.reset()
        Service.reset()
        Live.reset()

    def test_env_loader_and_typed_helpers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_file = os.path.join(tmp, ".env")
            with open(env_file, "w", encoding="utf-8") as fh:
                fh.write(
                    '# comment\n'
                    'export LYN_TEST_STR="hello\\nworld"\n'
                    'LYN_TEST_INT=42 # trailing comment\n'
                    'LYN_TEST_BOOL=true\n'
                )
            loaded = Env.load(env_file, overwrite=True)
            self.assertEqual(loaded["LYN_TEST_STR"], "hello\nworld")
            self.assertEqual(Env.int("LYN_TEST_INT"), 42)
            self.assertTrue(Env.bool("LYN_TEST_BOOL"))
            self.assertEqual(Env.require("LYN_TEST_INT"), "42")
            with self.assertRaises(KeyError):
                Env.require("LYN_DEFINITELY_MISSING_VAR_XYZ")

    def test_db_sqlite_query_model_live_and_migrator(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "app.db")
            Db.register(lambda: Db.Connection(path=db_path, wal=True))

            migrator = Db.Migrator()
            ran1 = migrator.run(
                [
                    ("001_notes", "CREATE TABLE notes (id INTEGER PRIMARY KEY AUTOINCREMENT, body TEXT NOT NULL, done INTEGER DEFAULT 0)")
                ]
            )
            self.assertEqual(ran1, ["001_notes"])
            self.assertEqual(migrator.run([("001_notes", "INVALID SQL")]), [])

            class Note(Db.Model):
                table_name = "notes"
                live_channel = "notes"
                fillable = ("body", "done")

            Live.channel("notes", lambda _u=None: True)
            n1 = Note.create({"body": "First note", "done": 0})
            n2 = Note.create({"body": "Second note", "done": 1})
            self.assertEqual(n1["body"], "First note")
            self.assertEqual(Db.table("notes").where("done", 1).count(), 1)
            self.assertTrue(Db.table("notes").where("id", "IN", [n1["id"], n2["id"]]).exists())

            rows, tracked = Live.track_channels(lambda: Note.all())
            self.assertEqual(len(rows), 2)
            self.assertIn("notes", tracked)

            Note.update_by_id(n1["id"], {"body": "Updated note"})
            self.assertEqual(Note.find(n1["id"])["body"], "Updated note")  # type: ignore[index]

            # Transaction rollback
            try:
                with Db.connection().transaction() as conn:
                    conn.table("notes").insert({"body": "Will rollback"})
                    raise RuntimeError("boom")
            except RuntimeError:
                pass
            self.assertEqual(Db.table("notes").count(), 2)

            Note.destroy(n2["id"])
            self.assertEqual(Db.table("notes").count(), 1)

    def test_cache_memory_file_and_resp2_redis(self) -> None:
        # MemoryStore
        Cache.put("k1", {"a": 1}, ttl=10)
        self.assertEqual(Cache.get("k1"), {"a": 1})
        self.assertEqual(Cache.remember("k2", lambda: "computed", ttl=10), "computed")
        self.assertEqual(Cache.increment("hits", 3), 3)
        self.assertEqual(Cache.increment("hits", 2), 5)
        Cache.forget("k1")
        self.assertIsNone(Cache.get("k1"))

        # FileStore
        with tempfile.TemporaryDirectory() as tmp:
            fs = Cache.FileStore(tmp)
            fs.put("hello", [1, 2, 3], ttl=60)
            self.assertEqual(fs.get("hello"), [1, 2, 3])
            fs.flush()
            self.assertIsNone(fs.get("hello"))

        # Pure-Python RESP2 RedisStore against mock TCP server
        store_kv: dict[str, str] = {}
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(5)
        port = srv.getsockname()[1]
        stop_ev = threading.Event()

        def mock_redis() -> None:
            srv.settimeout(0.2)
            while not stop_ev.is_set():
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                with conn:
                    rf = conn.makefile("rb")
                    hdr = rf.readline()
                    if not hdr or not hdr.startswith(b"*"):
                        continue
                    n = int(hdr[1:].strip())
                    parts: list[str] = []
                    for _ in range(n):
                        sz = int(rf.readline()[1:].strip())
                        parts.append(rf.read(sz).decode("utf-8"))
                        rf.read(2)
                    cmd = parts[0].upper()
                    if cmd == "SET":
                        store_kv[parts[1]] = parts[2]
                        conn.sendall(b"+OK\r\n")
                    elif cmd == "GET":
                        if parts[1] in store_kv:
                            v = store_kv[parts[1]].encode("utf-8")
                            conn.sendall(f"${len(v)}\r\n".encode() + v + b"\r\n")
                        else:
                            conn.sendall(b"$-1\r\n")
                    elif cmd == "INCRBY":
                        cur = int(store_kv.get(parts[1], "0")) + int(parts[2])
                        store_kv[parts[1]] = str(cur)
                        conn.sendall(f":{cur}\r\n".encode())
                    else:
                        conn.sendall(b"+OK\r\n")

        th = threading.Thread(target=mock_redis, daemon=True)
        th.start()
        try:
            rs = Cache.RedisStore(host="127.0.0.1", port=port, prefix="test:")
            rs.put("user", {"name": "Ada"})
            self.assertEqual(rs.get("user"), {"name": "Ada"})
            self.assertEqual(rs.increment("cnt", 4), 4)
        finally:
            stop_ev.set()
            srv.close()
            th.join(timeout=2)

    def test_queue_progress_dedup_retries_and_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            Queue.use_directory(tmp)
            Live.channel("job:*", lambda _u=None: True)

            def process_job(payload: dict, job: Queue.JobContext) -> dict:
                job.progress(50, "Halfway")
                return {"doubled": payload["n"] * 2}

            Queue.define("double", process_job)
            jid1 = Queue.dispatch("double", {"n": 21}, unique_key="dup-1")
            jid2 = Queue.dispatch("double", {"n": 99}, unique_key="dup-1")
            self.assertEqual(jid1, jid2)

            ran = Queue.work_all()
            self.assertEqual(len(ran), 1)
            prog = Queue.progress(jid1)
            self.assertEqual(prog["status"], "completed")  # type: ignore[index]
            self.assertEqual(prog["percent"], 100)  # type: ignore[index]
            self.assertEqual(prog["result"], {"doubled": 42})  # type: ignore[index]

            # Failing job -> retries -> dead-letter -> retry_failed
            Queue.define("flaky", lambda _p, _j: (_ for _ in ()).throw(RuntimeError("boom")), max_attempts=1)
            fid = Queue.dispatch("flaky", {})
            Queue.work_all()
            self.assertEqual(len(Queue.failed_jobs()), 1)
            self.assertEqual(Queue.retry_failed(fid), 1)
            self.assertEqual(Queue.progress(fid)["status"], "queued")  # type: ignore[index]

    def test_schedule_cron_matching(self) -> None:
        ran_names: list[str] = []
        Schedule.every_minute("min", lambda: ran_names.append("min"))
        Schedule.daily_at("morning", "08:30", lambda: ran_names.append("morning"))
        Schedule.cron("weekdays", "*/15 9-17 * * 1-5", lambda: ran_names.append("weekdays"))

        t_morning = datetime(2026, 12, 16, 8, 30)  # Wednesday
        due = Schedule.run_due(t_morning)
        self.assertEqual(due, ["min", "morning"])

        t_work = datetime(2026, 12, 16, 10, 45)  # Wednesday
        self.assertTrue(Schedule.matches("*/15 9-17 * * 1-5", t_work))
        self.assertFalse(Schedule.matches("*/15 9-17 * * 1-5", datetime(2026, 12, 20, 10, 45)))  # Sunday

    def test_storage_local_and_s3_sigv4(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            disk = Storage.LocalDisk(root=tmp, public_prefix="/uploads", secret="s3cr3t")
            Storage.register("local", disk)
            disk.put("a/hello.txt", b"hello world")
            self.assertTrue(disk.exists("a/hello.txt"))
            self.assertEqual(disk.get("a/hello.txt"), b"hello world")
            self.assertEqual(disk.list("a"), ["a/hello.txt"])

            signed = disk.signed_url("a/hello.txt", expires=600)
            qs = dict(p.split("=", 1) for p in signed.split("?", 1)[1].split("&"))
            self.assertTrue(disk.verify_signed_url("a/hello.txt", qs["expires"], qs["sig"]))
            self.assertFalse(disk.verify_signed_url("a/hello.txt", qs["expires"], "bad-sig"))

            with self.assertRaises(ValueError):
                disk.put("../escape.txt", b"no")

            disk.delete("a/hello.txt")
            self.assertFalse(disk.exists("a/hello.txt"))

        s3 = Storage.S3Disk(bucket="demo", access_key="AKIA", secret_key="SECRET", region="us-east-1")
        url = s3.signed_url("docs/test.pdf", method="GET", expires=300, now=datetime(2026, 12, 16, 0, 0, tzinfo=timezone.utc))
        self.assertIn("X-Amz-Algorithm=AWS4-HMAC-SHA256", url)
        self.assertIn("X-Amz-Signature=", url)
        self.assertIn("/docs/test.pdf?", url)

    def test_mail_component_rendering_and_drivers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "ui"), exist_ok=True)
            with open(os.path.join(tmp, "ui", "welcome.lynpy"), "w", encoding="utf-8") as fh:
                fh.write("def WelcomeEmail(name: str):\n    return <h1>Hello {name}!</h1>\n")
            project = Project.from_config(tmp)
            mailbox = Mail.fake()
            Mail.default_from = "bot@lynpy.dev"
            Mail.deliver_component(
                project=project,
                component="WelcomeEmail",
                props={"name": "Guido"},
                to="guido@example.com",
                subject="Welcome",
            )
            self.assertEqual(len(mailbox.sent), 1)
            self.assertEqual(mailbox.sent[0].html, "<h1>Hello Guido!</h1>")

            buf = io.StringIO()
            Mail.use(Mail.LogDriver(io=buf))
            Mail.deliver(to="a@b.com", subject="Ping", text="ok")
            self.assertIn("[Lyn.Mail] To: a@b.com", buf.getvalue())

    def test_auth_events_and_service_mesh(self) -> None:
        Auth.set_secret("unit-test-secret")
        h = Auth.hash_password("hunter2", iterations=10_000)
        self.assertTrue(Auth.verify_password("hunter2", h))
        self.assertFalse(Auth.verify_password("wrong", h))

        tok = Auth.encode_session({"id": 7, "role": "admin"}, ttl=3600)
        self.assertEqual(Auth.decode_session(tok)["id"], 7)  # type: ignore[index]
        self.assertIsNone(Auth.decode_session(tok + "tampered"))

        pkce = Auth.pkce_pair()
        self.assertEqual(pkce["method"], "S256")
        auth_url = Auth.oauth_authorize_url(
            endpoint="https://idp.example/authorize",
            client_id="cid",
            redirect_uri="http://localhost/cb",
            code_challenge=pkce["challenge"],
        )
        self.assertIn("code_challenge_method=S256", auth_url)

        # Middleware test
        req = Request.build(method="GET", path="/", headers={"cookie": f"lyn_session={tok}"})
        mw = Auth.session_middleware()
        seen_user = {}

        def nxt(r: Request) -> Response:
            seen_user["u"] = r.user
            return Response.text("ok")

        mw(req, nxt)
        self.assertEqual(seen_user["u"]["id"], 7)

        # Events
        hits: list[int] = []
        Events.on("ping", lambda p: hits.append(p["n"]))
        Events.once("ping", lambda p: hits.append(p["n"] * 10))
        Events.emit("ping", {"n": 2})
        Events.emit("ping", {"n": 3})
        self.assertEqual(hits, [2, 20, 3])

        # Service HMAC + live HTTP RPC mesh call
        sig = Service.sign(b'{"fn":"x"}', "mesh-key")
        self.assertTrue(Service.verify_signature(b'{"fn":"x"}', sig, "mesh-key"))
        self.assertFalse(Service.verify_signature(b'{"fn":"x"}', "bad", "mesh-key"))

        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "ui", "pages"), exist_ok=True)
            with open(os.path.join(tmp, "ui", "pages", "index.lynpy"), "w", encoding="utf-8") as fh:
                fh.write(
                    """
def compute_sum(a: int, b: int) -> int:
    return a + b

def Index():
    x = state(0)
    return <button onClick={lambda: (x := compute_sum(1, 2))}>{x}</button>
"""
                )
            app = App.from_config(tmp)
            srv = DevServer(app, host="127.0.0.1", port=0, quiet=True)
            srv.start(background=True)
            try:
                # The receiving node accepts signed mesh calls only with the same secret.
                Service.set_secret("mesh-key")
                Service.register("math", f"http://127.0.0.1:{srv.port}", secret="mesh-key")
                self.assertEqual(Service.call("math", "compute_sum", [19, 23]), 42)
            finally:
                srv.stop()


if __name__ == "__main__":
    unittest.main()
