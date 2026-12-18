"""What answers at /_lyn/rpc: only functions browser code calls; signed mesh calls, each of them once."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
import unittest
from typing import Any
from unittest.mock import patch

from lyn import Service
from lyn.errors import CompileError
from lyn.http.app import App
from lyn.http.request import Request
from lyn.project import Project

SECRET = "s" * 40
PAGE = '''
def _hidden():
    return "private"

def clicked(x):
    return _hidden() + str(x)

def called(x):
    return ["called", x]

def listed():
    return [1]

def uncalled():
    return "uncalled"

@route("/api/thing", method="POST")
def endpoint():
    return {"ok": True}

@admin
def wipe():
    return "wiped"

@service("billing")
def charge(cents: int):
    return {"cents": cents, "by": (Auth.user() or {}).get("id")}

@service("billing")
def shared(x):
    return x

def Index():
    rows = live(lambda: listed(), channel="rows")
    data, status, error, loading, run = call(lambda: called(1))
    return <div>
        <button onClick={lambda: clicked(2)}>a</button>
        <button onClick={lambda: shared(3)}>b</button>
        <button onClick={lambda: run()}>c</button>
        {len(rows)}{uncalled()}
    </div>
'''


class RpcRuleTest(unittest.TestCase):
    def setUp(self) -> None:
        Service.reset()
        Service.set_secret(SECRET)
        self.app = self.make_app({"ui/pages/index.lynpy": PAGE})

    def tearDown(self) -> None:
        Service.reset()

    def make_app(self, files: dict[str, str]) -> App:
        root = tempfile.mkdtemp(prefix="lyn_rpc_rule_")
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        for name, text in files.items():
            path = os.path.join(root, name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(text)
        return App(Project(root))

    def rpc(self, fn: str, args: list[Any] | None = None, headers: dict[str, str] | None = None) -> tuple[int, Any]:
        body = json.dumps({"fn": fn, "args": args or []}).encode()
        return self.send(body, headers or {})

    def send(self, body: bytes, headers: dict[str, str]) -> tuple[int, Any]:
        res = self.app.handle(Request.build(
            method="POST", path="/_lyn/rpc", body=body,
            headers={"content-type": "application/json", "x-lyn-rpc": "1", **headers},
        ))
        return res.status, json.loads(res.body_string)

    def signed(self, fn: str, args: list[Any], **more: Any) -> tuple[bytes, dict[str, str]]:
        body = json.dumps({"fn": fn, "args": args, "ts": int(time.time()), "nonce": os.urandom(8).hex(), **more}).encode()
        return body, {"x-lyn-service-sig": Service.sign(body, SECRET)}

    def test_only_functions_browser_code_calls_answer(self) -> None:
        for fn, args in (("clicked", [2]), ("called", [1]), ("listed", []), ("shared", [3])):
            self.assertEqual(self.rpc(fn, args)[0], 200, fn)
        for fn in ("_hidden", "uncalled", "endpoint", "wipe", "charge", "Index", "nothing"):
            status, data = self.rpc(fn)
            self.assertEqual((status, data["error"]), (404, f"Unknown server function '{fn}'"))

    def test_a_private_function_the_browser_calls_is_an_error(self) -> None:
        page = "def _wipe():\n    return 1\n\ndef Index():\n    return <button onClick={lambda: _wipe()}>x</button>\n"
        with self.assertRaisesRegex(CompileError, r"_wipe\(\) is private"):
            self.make_app({"ui/pages/index.lynpy": page})

    def test_a_signed_call_reaches_a_service_function_no_browser_code_calls(self) -> None:
        status, data = self.send(*self.signed("charge", [4900], user={"id": 7}))
        self.assertEqual((status, data["result"]), (200, {"cents": 4900, "by": 7}))
        self.assertEqual(self.send(*self.signed("uncalled", []))[0], 404)
        body, _ = self.signed("charge", [1])
        self.assertEqual(self.send(body, {"x-lyn-service-sig": "0" * 64})[0], 401)

    def test_two_equal_calls_in_one_second_work_and_a_replay_does_not(self) -> None:
        sent: list[tuple[bytes, dict[str, str]]] = []

        class Answer:
            status = 200

            def __init__(self, data: bytes) -> None:
                self.data = data

            def read(self) -> bytes:
                return self.data

            def __enter__(self) -> Answer:
                return self

            def __exit__(self, *exc: Any) -> None:
                pass

        def deliver(req: Any, timeout: float = 0) -> Answer:
            headers = {k.lower(): v for k, v in req.header_items()}
            sent.append((req.data, headers))
            return Answer(json.dumps(self.send(req.data, headers)[1]).encode())

        Service.register("billing", "http://node.test", secret=SECRET)
        with patch("time.time", return_value=time.time()), patch("urllib.request.urlopen", deliver), \
                patch.dict(os.environ, {"LYN_SPLIT_ROLE": "billing"}):
            self.assertEqual(Service.call("billing", "charge", [5])["cents"], 5)
            self.assertEqual(Service.call("billing", "charge", [5])["cents"], 5)
            self.assertNotEqual(sent[0][0], sent[1][0])
            status, data = self.send(*sent[0])
        self.assertEqual((status, data["error"]), (401, "Service call replayed"))

    def test_a_call_from_another_site_is_refused(self) -> None:
        self.assertEqual(self.rpc("clicked", [1], {"sec-fetch-site": "cross-site"})[0], 403)
        for site in ("same-origin", "none"):
            self.assertEqual(self.rpc("clicked", [1], {"sec-fetch-site": site})[0], 200)


if __name__ == "__main__":
    unittest.main()
