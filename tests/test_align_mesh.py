"""Named middleware, and services on several nodes: taking turns, errors that pass through, `serve --split`."""

from __future__ import annotations

import http.server
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from typing import Any
from unittest.mock import patch

from lyn import App, AppTester, Auth, Config, Middleware, Project, Response, RpcError, Service
from lyn.errors import CompileError
from lyn.split import PACKAGE_ROOT, Split

SECRET = "m" * 40
USED: set[int] = set()
PORTS = os.environ.get("LYN_TEST_PORTS", "0")  # `4843-4859`: the ports to use
SPLIT_PORT = int(PORTS.partition("-")[2] or 1) - 1 or None  # the last two, for the services


def free_port() -> int:
    """A free port, from LYN_TEST_PORTS when it is set."""
    first, _, last = PORTS.partition("-")
    for port in range(int(first), int(last or 2) - 1):
        if port in USED:
            continue
        try:
            with socket.create_server(("127.0.0.1", port)) as sock:
                got = int(sock.getsockname()[1])
        except OSError:
            continue
        if port:
            USED.add(port)
        return got
    USED.clear()
    raise RuntimeError("No free port in LYN_TEST_PORTS")


def make_app(root: str, files: dict[str, str], **config: Any) -> App:
    for name, text in files.items():
        path = os.path.join(root, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
    cfg = Config(root=root)
    for key, val in config.items():
        setattr(cfg, key, val)
    return App(Project(cfg))


class MiddlewareTest(unittest.TestCase):
    FILES = {
        "ui/pages/index.lynpy": '''
from lyn import Auth, Response

@middleware("log", "members")
def pay(id: int):
    return {"paid": id, "by": Auth.user()}

def Index():
    def go():
        pay(1)
    return <button onClick={go}>Pay</button>

@route("/api/pay", method="POST")
@middleware("members")
def pay_api(id: int):
    return {"paid": id}
''',
        "ui/pages/club/layout.lynpy": '''
middleware("members")
def Layout(children=None):
    return <main>{children}</main>
''',
        "ui/pages/club/index.lynpy": '@middleware("log")\ndef Index():\n    return <p>Welcome to the club</p>\n',
    }

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(Middleware.reset)
        self.addCleanup(Auth.reset)
        self.seen: list[str] = []
        self.app = make_app(self.tmp.name, self.FILES)
        self.http = AppTester(self.app)

        @Middleware.define("members")
        def members(req: Any, next_fn: Any) -> Any:
            self.seen.append("members")
            if not (req.user and req.user.get("member")):
                return Response.redirect("/join")
            return next_fn(req)

        Middleware.define("log", lambda req, next_fn: (self.seen.append("log"), next_fn(req))[1])

    def test_layouts_pages_endpoints_and_functions(self) -> None:
        self.assertEqual(self.http.get("/club").assert_status(302).header("location"), "/join")
        self.http.post_json("/api/pay", {"id": 1}).assert_status(302)
        self.http.rpc("pay", [1]).assert_status(403)
        self.seen.clear()
        self.http.acting_as({"id": 1, "member": True})
        self.http.get("/club").assert_ok().assert_see("Welcome to the club")
        self.assertEqual(self.seen, ["members", "log"])
        self.http.post_json("/api/pay", {"id": 1}).assert_ok()
        self.seen.clear()
        self.http.rpc("pay", [3]).assert_ok().assert_json_path("result.paid", 3)
        self.assertEqual(self.seen, ["log", "members"])

    def test_app_wide_from_lyn_json(self) -> None:
        self.app.project.config.middleware = ["members"]
        self.http.get("/").assert_status(302)
        with open(os.path.join(self.tmp.name, "lyn.json"), "w", encoding="utf-8") as fh:
            fh.write('{"middleware": ["log", "members"]}')
        self.assertEqual(Config.load_file(self.tmp.name).middleware, ["log", "members"])

    def test_the_user_a_middleware_signs_in_is_the_one_the_function_sees(self) -> None:
        Middleware.define("members", lambda req, nxt: (Auth.login({"id": 9, "member": True}), nxt(req))[1])
        self.http.rpc("pay", [3]).assert_json_path("result.by.id", 9)

    def test_an_error_or_a_text_answer_refuses_with_its_status(self) -> None:
        def closed(_req: Any, _next: Any) -> Any:
            raise RpcError("Closed on Sundays", 423)

        Middleware.define("members", closed)
        self.http.rpc("pay", [1]).assert_status(423).assert_json_path("error", "Closed on Sundays")
        Middleware.define("members", lambda req, nxt: Response.text("Too soon", status=425))
        self.http.rpc("pay", [1]).assert_status(425).assert_json_path("error", "Too soon")

    def test_an_unknown_name_is_never_skipped(self) -> None:
        Middleware.reset()
        with self.assertLogs("lyn", "ERROR"):
            self.http.get("/club").assert_status(500)
            self.http.rpc("pay", [1]).assert_status(500)

    def test_middleware_that_would_never_run_is_a_compile_error(self) -> None:
        for source, said in (
            ('@middleware("x")\ndef helper():\n    return 1\n\ndef Index():\n    return <p>{helper()}</p>\n', "never runs"),
            ('@middleware("x")\ndef Card():\n    return <p>1</p>\n\ndef Index():\n    return <Card />\n', "does nothing on <Card>"),
            ('middleware("x")\n\nA = 1\n\ndef Index():\n    return <p>1</p>\n', "protects nothing"),
            ("@middleware\ndef Index():\n    return <p>1</p>\n", "needs arguments"),
        ):
            with self.subTest(said), tempfile.TemporaryDirectory() as tmp, self.assertRaisesRegex(CompileError, said):
                make_app(tmp, {"ui/pages/index.lynpy": source})


class Node(http.server.BaseHTTPRequestHandler):
    """Answers every call with the status and body the test sets."""

    answer: tuple[int, dict[str, Any] | str]
    calls: list[dict[str, Any]]

    def do_POST(self) -> None:
        self.calls.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
        body = (self.answer[1] if isinstance(self.answer[1], str) else json.dumps(self.answer[1])).encode()
        self.send_response(self.answer[0])
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        pass


PAGE = '''
import os

@service("billing")
def charge(cents: int, note: str = ""):
    return {"cents": cents, "note": note, "pid": os.getpid(), "role": os.environ.get("LYN_SPLIT_ROLE", "")}

@service("billing")
def refuse(cents: int):
    return validate({"cents": cents}, {"cents": "int|min:100"})

def Index():
    def go():
        charge(5)
        refuse(5)
    return <button onClick={go}>Pay</button>
'''


class ServiceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(Service.reset)
        self.http = AppTester(make_app(self.tmp.name, {"ui/pages/index.lynpy": PAGE}))

    def node(self, answer: tuple[int, dict[str, Any] | str] = (200, {"ok": True, "result": 1})) -> tuple[str, Any]:
        handler = type("Handler", (Node,), {"answer": answer, "calls": []})
        server = http.server.ThreadingHTTPServer(("127.0.0.1", free_port()), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}", handler

    @staticmethod
    def dead_url() -> str:
        return f"http://127.0.0.1:{free_port()}"

    def test_calls_take_turns_and_pass_over_a_dead_node(self) -> None:
        one, first = self.node()
        two, second = self.node()
        Service.register("billing", [one, two], secret=SECRET)
        for _ in range(4):
            Service.call("billing", "charge", [1])
        self.assertEqual((len(first.calls), len(second.calls)), (2, 2))
        Service.register("billing", f"{self.dead_url()}, {one}", secret=SECRET)
        with self.assertLogs("lyn", "WARNING"):
            for _ in range(4):
                Service.call("billing", "charge", {"cents": 1, "note": "x"})
        self.assertEqual(len(first.calls), 6)
        self.assertEqual(first.calls[-1]["args"], {"cents": 1, "note": "x"})

    def test_a_call_that_was_sent_is_never_sent_again(self) -> None:
        bad, calls = self.node((500, {"ok": False, "error": "boom"}))
        good, other = self.node()
        Service.register("billing", [bad, good], secret=SECRET)
        with self.assertRaises(Service.Error) as ctx:
            Service.call("billing", "charge", [1])
        self.assertEqual((ctx.exception.status, len(calls.calls), len(other.calls)), (500, 1, 0))

    def test_the_visitor_gets_the_functions_own_error(self) -> None:
        errors = {"ok": False, "error": "cents must be at least 100", "data": {"errors": {"cents": ["must be at least 100"]}}}
        url, _ = self.node((422, errors))
        Service.register("billing", url, secret=SECRET)
        res = self.http.rpc("refuse", [5]).assert_status(422)
        self.assertEqual((res.json["error"], res.json["data"]), (errors["error"], errors["data"]))

    def test_setup_mistakes_and_crashes_stay_inside(self) -> None:
        for answer, status in (
            ((401, {"ok": False, "error": "Invalid service signature"}), 500),
            ((500, {"ok": False, "error": "secret path"}), 500),
            ((503, {"ok": False, "error": "This node has no LYN_SERVICE_SECRET"}), 503),
        ):
            url, _ = self.node(answer)
            Service.register("billing", url, secret=SECRET)
            with self.subTest(answer), self.assertLogs("lyn", "ERROR"):
                res = self.http.rpc("charge", [1]).assert_status(status)
                self.assertNotIn(answer[1]["error"], res.body)
        for status, seen in (200, 503), (404, 503), (403, 503), (500, 500), (503, 503):  # a wrong address, or a proxy's page
            url, _ = self.node((status, "<h1>Welcome</h1>"))
            Service.register("billing", url, secret=SECRET)
            with self.subTest(status), self.assertLogs("lyn", "ERROR") as logged:
                self.http.rpc("charge", [1]).assert_status(seen)
            self.assertIn(f"gave no JSON (HTTP {status})", "".join(logged.output))
        Service.register("billing", self.dead_url(), secret=SECRET)
        with self.assertLogs("lyn", "WARNING"):
            self.http.rpc("charge", [1]).assert_status(503).assert_json_path("error", "The billing service is not available")

    def test_the_carried_user_has_no_secrets(self) -> None:
        url, node = self.node()
        Service.register("billing", url, secret=SECRET)
        user = {"id": 1, "role": "x", "password": "p", "password_hash": "h", "remember_token": "t", "api_key": "k"}
        Service.call("billing", "charge", [1], user=user)
        self.assertEqual(node.calls[0]["user"], {"id": 1, "role": "x"})

    def test_urls_are_checked(self) -> None:
        for wrong in ("", " , ", "billing:8081", "ftp://x"):
            with self.subTest(wrong), self.assertRaises(ValueError):
                Service.register("billing", wrong)


@unittest.skipUnless(hasattr(os, "getppid") and os.name == "posix", "needs POSIX processes")
class SplitTest(unittest.TestCase):
    def test_services_run_in_processes_of_their_own(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            http = AppTester(make_app(tmp, {"ui/pages/index.lynpy": PAGE}))
            self.addCleanup(Service.reset)
            split = Split(tmp, ["billing"], replicas=2, port=SPLIT_PORT, args=["--no-hot"])
            self.addCleanup(split.stop)
            split.start()
            pids = set()
            for _ in range(2):
                got = http.rpc("charge", [7]).assert_ok().json["result"]
                self.assertEqual((got["cents"], got["role"]), (7, "billing"))
                pids.add(got["pid"])
            self.assertEqual(pids, {n.process.pid for n in split.nodes if n.process})
            http.rpc("refuse", [5]).assert_status(422)
            # One that stops is passed over, then started again
            first = split.nodes[0]
            assert first.process is not None
            old = first.process
            old.kill()
            old.wait()
            with self.assertLogs("lyn", "WARNING"):
                http.rpc("charge", [7]).assert_ok()
                http.rpc("charge", [7]).assert_ok()
                deadline = time.monotonic() + 10
                while first.process is old and time.monotonic() < deadline:
                    time.sleep(0.05)
            self.assertIsNot(first.process, old)
            running = [n.process for n in split.nodes if n.process]
            split.stop()
            self.assertTrue(all(p.poll() is not None for p in running))

    def test_a_service_that_cannot_start_stops_the_rest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            split = Split(os.path.join(tmp, "nowhere"), ["billing"], args=["--no-such-option"])
            with self.assertRaisesRegex(Service.Error, "stopped while starting"), patch.dict(os.environ, {"PYTHONWARNINGS": ""}):
                split.start()

    def test_serve_split_stops_its_services_on_sigterm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            make_app(tmp, {"ui/pages/index.lynpy": PAGE})
            port = free_port()
            proc = subprocess.Popen(
                [sys.executable, "-u", "-m", "lyn", "serve", tmp, f"--port={port}", "--split", "--no-hot", *([f"--split-port={SPLIT_PORT}"] if SPLIT_PORT else [])],
                env={**os.environ, "PYTHONPATH": PACKAGE_ROOT}, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            )
            self.addCleanup(proc.stdout.close)  # type: ignore[union-attr]
            self.addCleanup(proc.wait)
            self.addCleanup(proc.kill)
            url = ""
            for line in proc.stdout:  # type: ignore[union-attr]
                if line.startswith("Service billing"):
                    url = line.split("->")[1].strip()
                if f":{port}" in line:
                    break
            self.assertTrue(url)
            node = ("127.0.0.1", int(url.rsplit(":", 1)[1]))
            socket.create_connection(node, timeout=2).close()
            proc.send_signal(signal.SIGTERM)
            proc.wait(timeout=10)
            with self.assertRaises(OSError):
                socket.create_connection(node, timeout=2).close()


if __name__ == "__main__":
    unittest.main()
