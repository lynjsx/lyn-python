"""Regression tests for the server side of feedback/doc-challenge-2026-12-17.md. Each test names its finding."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import textwrap
import time
import unittest
import urllib.error
import urllib.request

from lyn import App, Auth, DevServer, Live, Service
from lyn.errors import RpcError
from lyn.http.request import Request
from lyn.http.uploaded_file import UploadedFile

from test_feedback1_security import call, make_app, rpc

INDEX = "def Index():\n    return <p>home</p>\n"
JSON_HDRS = {"content-type": "application/json"}
RPC_HDRS = {"content-type": "application/json", "x-lyn-rpc": "1"}

ENDPOINTS = '''
@route("/api/shift", method="GET")
def shift(a: str = "A", b: str = "B", c: int = 7):
    return {"a": a, "b": b, "c": c}

@route("/api/shift2/{item_id}", methods=["GET", "POST"])
def shift2(item_id: int, request, limit: int = 10, sort: str = "id"):
    return {"item_id": item_id, "limit": limit, "sort": sort, "method": request.method}

@route("/api/tags")
def tags(tag: list = None, ids: list[int] = None):
    return {"tag": tag, "ids": ids}

@route("/api/expr", method="POST")
def expr_endpoint(src: str, env: dict = None):
    return {"len": len(src), "env": env}

@route("/api/json", method="POST")
def json_endpoint(request):
    return {"echo": request.json}

@route("/api/nan")
def nan_endpoint():
    return {"x": float("nan"), "y": [float("inf"), -float("inf"), 1.5]}

@route("/api/me")
def me(request):
    return {"user": request.user}

@route("/api/conflict")
def conflict():
    raise RpcError("taken", 409)
'''

RPCS = '''
def co_int(x: int):
    return [repr(x), type(x).__name__]

def co_float(x: float):
    return [repr(x), type(x).__name__]

def co_str(x: str):
    return [repr(x), type(x).__name__]

def co_bool(x: bool):
    return [repr(x), type(x).__name__]

def co_list(x: list):
    return [repr(x), type(x).__name__]

def co_ids(x: list[int]):
    return x

def co_dict(x: dict):
    return [repr(x), type(x).__name__]

def co_opt(x: int | None):
    return repr(x)

def co_default(x: int = None):
    return repr(x)

def echo(x):
    return x

def inf():
    return {"v": float("inf"), "n": float("nan")}

def who(request, x: int):
    return {"x": x, "path": request.path, "cookie": request.cookies.get("theme"), "user": Auth.user()}

def Index():
    return <button onClick={lambda: [co_int(1), co_float(1), co_str("a"), co_bool(True), co_list([]), co_ids([]),
        co_dict({}), co_opt(1), co_default(1), echo(1), inf(), who(1)]}>go</button>
'''


class DocChallengeServerTest(unittest.TestCase):
    def setUp(self) -> None:
        Live.reset()
        Service.reset()
        Auth.reset()
        self._dirs: list[str] = []
        self._servers: list[DevServer] = []
        self._env = os.environ.pop("LYN_ENV", None)

    def tearDown(self) -> None:
        for srv in self._servers:
            srv.stop()
        for d in self._dirs:
            shutil.rmtree(d, ignore_errors=True)
        Auth.reset()
        Live.reset()
        if self._env is not None:
            os.environ["LYN_ENV"] = self._env

    def app(self, files: dict[str, str], **cfg: object) -> App:
        root, app = make_app({"ui/pages/index.lynpy": INDEX, **files}, **cfg)
        self._dirs.append(root)
        return app

    def get_json(self, app: App, path: str, headers: dict[str, str] | None = None) -> tuple[int, object]:
        res = call(app, "GET", path, headers)
        return res.status, json.loads(res.body_string)

    def post_json(self, app: App, path: str, body: bytes | str) -> tuple[int, object]:
        res = call(app, "POST", path, JSON_HDRS, body)
        return res.status, json.loads(res.body_string)

    # --- DC-02 / DC-23: endpoint parameters --------------------------------------------------------------------

    def test_dc02_endpoint_parameters_bind_by_name(self) -> None:
        app = self.app({"ui/api/shift.lynpy": ENDPOINTS})
        cases = {
            "/api/shift?b=2": {"a": "A", "b": "2", "c": 7},
            "/api/shift?c=3": {"a": "A", "b": "B", "c": 3},
            "/api/shift?b=2&c=3": {"a": "A", "b": "2", "c": 3},
            "/api/shift2/9?sort=name": {"item_id": 9, "limit": 10, "sort": "name", "method": "GET"},
            "/api/shift2/9?limit=5": {"item_id": 9, "limit": 5, "sort": "id", "method": "GET"},
        }
        for path, want in cases.items():
            self.assertEqual(self.get_json(app, path), (200, want), path)
        self.assertEqual(
            self.post_json(app, "/api/shift2/9", '{"sort": "name"}'),
            (200, {"item_id": 9, "limit": 10, "sort": "name", "method": "POST"}),
        )
        status, body = self.get_json(app, "/api/shift?c=abc")
        self.assertEqual((status, body), (400, {"ok": False, "error": "Invalid argument 'c': expected int", "data": None}))

    def test_dc23_int_path_parameter_that_is_not_an_int_matches_no_route(self) -> None:
        app = self.app({
            "ui/api/shift.lynpy": ENDPOINTS,
            "ui/pages/users.lynpy": '@route("/users/{user_id}")\ndef Users(user_id: int):\n    return <p>{user_id + 1}</p>\n',
        })
        self.assertEqual(call(app, "GET", "/api/shift2/abc?sort=name").status, 404)
        self.assertEqual(call(app, "POST", "/api/shift2/abc", JSON_HDRS, '{"sort": "x"}').status, 404)
        self.assertEqual(call(app, "GET", "/users/abc").status, 404)
        self.assertIn("<p>42</p>", call(app, "GET", "/users/41").body_string)

    def test_dc02_list_parameters_collect_repeated_keys(self) -> None:
        app = self.app({"ui/api/shift.lynpy": ENDPOINTS})
        self.assertEqual(self.get_json(app, "/api/tags?tag=a&tag=b&tag=c&ids=3&ids=1"), (200, {"tag": ["a", "b", "c"], "ids": [3, 1]}))
        self.assertEqual(self.get_json(app, "/api/tags?tag=solo"), (200, {"tag": ["solo"], "ids": None}))
        self.assertEqual(self.get_json(app, "/api/tags"), (200, {"tag": None, "ids": None}))
        self.assertEqual(self.get_json(app, "/api/tags?ids=x")[0], 400)

    # --- DC-17 / decision 5: JSON bodies -------------------------------------------------------------------------

    def test_dc17_endpoints_refuse_invalid_too_deep_and_nan_json(self) -> None:
        app = self.app({"ui/api/shift.lynpy": ENDPOINTS})
        deep = "[" * 65 + "]" * 65
        bodies = {
            deep: "nested deeper than 64 levels",
            "[" * 100_000 + "]" * 100_000: "nested deeper than 64 levels",
            '{"x": NaN}': "NaN is not JSON",
            '{"x": 1e400}': "too big for a float",
            "not json": "Invalid JSON payload",
        }
        for path in ("/api/json", "/api/expr"):
            for body, msg in bodies.items():
                status, out = self.post_json(app, path, body)
                self.assertEqual(status, 400, (path, body[:20]))
                self.assertFalse(out["ok"])
                self.assertIn("Invalid JSON payload", out["error"])
                self.assertIn(msg, out["error"], (path, body[:20]))
        self.assertEqual(self.post_json(app, "/api/json", "[" * 64 + "]" * 64)[0], 200)
        # the server keeps answering afterwards
        self.assertEqual(self.post_json(app, "/api/json", '{"a": [1]}'), (200, {"echo": {"a": [1]}}))

    def test_dc17_required_parameters_and_types(self) -> None:
        app = self.app({"ui/api/shift.lynpy": ENDPOINTS})
        self.assertEqual(self.post_json(app, "/api/expr", "{}"), (400, {"ok": False, "error": "Missing parameter(s): src", "data": None}))
        self.assertEqual(self.post_json(app, "/api/expr", '{"src": 5}'), (200, {"len": 1, "env": None}))
        self.assertEqual(self.post_json(app, "/api/expr", '{"src": "ab", "env": {"x": 1}}'), (200, {"len": 2, "env": {"x": 1}}))
        self.assertEqual(self.post_json(app, "/api/expr", '{"src": [1]}')[0], 400)
        self.assertEqual(self.post_json(app, "/api/expr", '{"src": "a", "env": [1]}')[0], 400)

    def test_dc17_rpc_says_when_json_is_too_deep(self) -> None:
        app = self.app({"ui/pages/index.lynpy": RPCS})
        arg = "[" * 63 + "]" * 63  # 63 + the envelope's object and args list: 65 levels
        res = call(app, "POST", "/_lyn/rpc", RPC_HDRS, '{"fn": "echo", "args": [%s]}' % arg)
        self.assertEqual(res.status, 400)
        self.assertEqual(json.loads(res.body_string)["error"], "Invalid JSON payload: nested deeper than 64 levels")
        ok = call(app, "POST", "/_lyn/rpc", RPC_HDRS, '{"fn": "echo", "args": [%s]}' % arg[1:-1])
        self.assertEqual(ok.status, 200)

    def test_decision4_lone_surrogate_reads_as_replacement_character(self) -> None:
        app = self.app({"ui/pages/index.lynpy": RPCS})
        res = call(app, "POST", "/_lyn/rpc", RPC_HDRS, '{"fn": "echo", "args": ["a\\udc00b\\ud83d\\ude00"]}')
        self.assertEqual(res.status, 200)
        self.assertEqual(json.loads(res.body_string)["result"], "a�b\U0001f600")

    # --- DC-11 / decision 6: NaN and infinity out -------------------------------------------------------------

    def test_dc11_nan_and_infinity_are_written_as_null(self) -> None:
        page = "def Index():\n    v = state(float('nan'))\n    w = state([float('inf'), 2.5])\n    return <p onClick={lambda: None}>{w}</p>\n"
        app = self.app({"ui/pages/index.lynpy": page, "ui/api/shift.lynpy": ENDPOINTS, "ui/pages/rpcs.lynpy": RPCS.replace("def Index", "def Rpcs")})
        res = call(app, "GET", "/")
        self.assertEqual(res.status, 200)
        state = res.body_string.split('data-pe-state="', 1)[1].split(">", 1)[1].split("</script>", 1)[0]
        self.assertEqual(json.loads(state)["state"], {"v": None, "w": [None, 2.5]})
        self.assertNotIn("NaN", state)
        self.assertEqual(self.get_json(app, "/api/nan"), (200, {"x": None, "y": [None, None, 1.5]}))
        out = rpc(app, "inf", [])
        self.assertEqual(out.status, 200)
        self.assertEqual(json.loads(out.body_string)["result"], {"v": None, "n": None})

    # --- DC-18: RPC argument types -----------------------------------------------------------------------------

    def test_dc18_rpc_arguments_are_checked_against_their_annotations(self) -> None:
        app = self.app({"ui/pages/index.lynpy": RPCS})
        good = [
            ("co_int", 3, ["3", "int"]), ("co_int", 2.0, ["2", "int"]), ("co_int", "12", ["12", "int"]),
            ("co_float", 2, ["2.0", "float"]), ("co_float", "1.5", ["1.5", "float"]),
            ("co_str", "x", ["'x'", "str"]), ("co_str", 5, ["'5'", "str"]),
            ("co_bool", True, ["True", "bool"]), ("co_bool", "false", ["False", "bool"]), ("co_bool", 1, ["True", "bool"]),
            ("co_list", [1, "a"], ["[1, 'a']", "list"]), ("co_ids", [1, "2"], [1, 2]),
            ("co_dict", {"a": 1}, ["{'a': 1}", "dict"]),
            ("co_opt", None, "None"), ("co_default", None, "None"), ("co_opt", 4, "4"),
        ]
        for fn, arg, want in good:
            res = rpc(app, fn, [arg])
            self.assertEqual((res.status, json.loads(res.body_string).get("result")), (200, want), (fn, arg))
        bad = [
            ("co_int", 2.7), ("co_int", True), ("co_int", None), ("co_int", "0x10"), ("co_int", [1]),
            ("co_float", True), ("co_float", "nan"), ("co_float", None),
            ("co_str", None), ("co_str", [1]), ("co_str", {"a": 1}), ("co_str", True),
            ("co_bool", "maybe"), ("co_bool", 2), ("co_bool", None),
            ("co_list", "abc"), ("co_list", {"a": 1}), ("co_list", None), ("co_ids", ["x"]),
            ("co_dict", []), ("co_dict", "x"), ("co_dict", None),
        ]
        for fn, arg in bad:
            res = rpc(app, fn, [arg])
            self.assertEqual(res.status, 400, (fn, arg, res.body_string))
            self.assertIn("Invalid argument 'x': expected", json.loads(res.body_string)["error"])

    # --- DC-20: the request in pages and RPCs --------------------------------------------------------------------

    def test_dc20_pages_and_rpcs_get_the_request(self) -> None:
        page = (
            "def Query(request=None, page: int = 1):\n"
            "    q = request.query.get('q', '')\n"
            "    return <p>{q}|{request.cookies.get('theme')}|{page}</p>\n"
        )
        app = self.app({"ui/pages/query.lynpy": page, "ui/pages/rpcs.lynpy": RPCS.replace("def Index", "def Rpcs")})
        html = call(app, "GET", "/query?q=hello&page=3", {"cookie": "theme=dark"}).body_string
        self.assertIn("<p>hello|dark|1</p>", html)  # (a URL never sets the page's other parameters)
        Auth.set_secret("x" * 40)
        tok = Auth.encode_session({"id": 5})
        res = rpc(app, "who", [7], {"cookie": f"theme=light; lyn_session={tok}"})
        out = json.loads(res.body_string)["result"]
        self.assertEqual((out["x"], out["path"], out["cookie"], out["user"]["id"]), (7, "/_lyn/rpc", "light", 5))
        self.assertEqual(rpc(app, "who", [7, 8]).status, 400)  # the browser can't pass the request itself

    def test_docs_examples_search_endpoint_and_page(self) -> None:
        endpoint = (
            '@route("/api/search")\n'
            'def search(q: str = "", page: int = 1, tag: list = None, ids: list[int] = None):\n'
            '    return {"q": q, "page": page, "tag": tag, "ids": ids}\n'
        )
        page = (
            "def Search(request=None):\n"
            "    q = request.query.get(\"q\", \"\")\n"
            "    page = int(request.query.get(\"page\", \"1\") or 1)\n"
            "    theme = request.cookies.get(\"theme\", \"light\")\n"
            "    user = Auth.user()\n"
            "    return <p>{q} page {page} ({theme})</p>\n"
        )
        app = self.app({"ui/api/search.lynpy": endpoint, "ui/pages/search.lynpy": page})
        self.assertEqual(
            self.get_json(app, "/api/search?page=2&tag=a&tag=b&ids=3&ids=1"),
            (200, {"q": "", "page": 2, "tag": ["a", "b"], "ids": [3, 1]}),
        )
        self.assertIn("<p>lyn page 2 (dark)</p>", call(app, "GET", "/search?q=lyn&page=2", {"cookie": "theme=dark"}).body_string)

    def test_docs_app_is_a_wsgi_application(self) -> None:
        import io

        app = self.app({})
        statuses: list[str] = []
        body = b"".join(app({"REQUEST_METHOD": "GET", "PATH_INFO": "/", "QUERY_STRING": "", "wsgi.input": io.BytesIO(b"")},
                            lambda status, headers, exc_info=None: statuses.append(status)))
        self.assertEqual(statuses, ["200 OK"])
        self.assertIn(b"<p>home</p>", body)

    # --- DC-19 / DC-21 / decision 8: bootstrap.py and middleware under `lynpy serve` ---------------------------

    def _bootstrap_project(self, header_value: str) -> str:
        root = tempfile.mkdtemp()
        self._dirs.append(root)
        files = {
            "lyn.json": json.dumps({"sources": ["ui"], "pages": "ui/pages", "bootstrap": "bootstrap.py"}),
            "ui/pages/index.lynpy": INDEX,
            "ui/api/me.lynpy": ENDPOINTS,
            "bootstrap.py": self._bootstrap_source(header_value),
        }
        for rel, src in files.items():
            path = os.path.join(root, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(src)
        return root

    @staticmethod
    def _bootstrap_source(value: str) -> str:
        return textwrap.dedent(f"""
            from lyn import Auth, Live
            Auth.set_secret("bootstrap-secret-0123456789-abcdefghijklmnop")
            Live.channel("feed")

            def tag(req, nxt):
                res = nxt(req)
                res.headers["x-boot"] = res.headers.get("x-boot", "") + "{value}"
                return res

            app.use(tag)
            app.use(Auth.session_middleware())
        """)

    def test_dc19_bootstrap_gets_the_app_and_request_user_is_set(self) -> None:
        root = self._bootstrap_project("1")
        app = App.from_config(root, hot=True)  # as `lynpy serve` makes it
        tok = Auth.encode_session({"id": 9, "role": "member"})
        res = call(app, "GET", "/api/me", {"cookie": f"lyn_session={tok}"})
        self.assertEqual(res.headers.get("x-boot"), "1")
        self.assertEqual(json.loads(res.body_string)["user"]["id"], 9)
        # without the middleware too: the user @auth sees is request.user
        app2 = self.app({"ui/api/me.lynpy": ENDPOINTS})
        self.assertEqual(json.loads(call(app2, "GET", "/api/me", {"cookie": f"lyn_session={tok}"}).body_string)["user"]["id"], 9)

    def test_dc21_an_edited_bootstrap_runs_again(self) -> None:
        root = self._bootstrap_project("1")
        app = App.from_config(root, hot=True)
        self.assertEqual(call(app, "GET", "/").headers.get("x-boot"), "1")
        self.assertEqual(call(app, "GET", "/").headers.get("x-boot"), "1")  # (runs once per edit)
        path = os.path.join(root, "bootstrap.py")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(self._bootstrap_source("22").replace('Live.channel("feed")', 'Live.channel("news")'))
        future = time.time() + 5
        os.utime(path, (future, future))
        res = call(app, "GET", "/")
        self.assertEqual(res.headers.get("x-boot"), "22")  # the old middleware is gone, not stacked
        self.assertIn("news", Live.channel_patterns())
        # lyn.json naming another bootstrap file
        other = os.path.join(root, "boot2.py")
        with open(other, "w", encoding="utf-8") as fh:
            fh.write(self._bootstrap_source("3"))
        cfg_path = os.path.join(root, "lyn.json")
        with open(cfg_path, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"sources": ["ui"], "pages": "ui/pages", "bootstrap": "boot2.py"}))
        os.utime(cfg_path, (future + 5, future + 5))
        self.assertEqual(call(app, "GET", "/").headers.get("x-boot"), "3")

    # --- DC-15 / DC-16: uploads ----------------------------------------------------------------------------------

    def test_dc15_text_declared_as_an_image_is_refused(self) -> None:
        allowed = ["image/*", "application/pdf", "text/plain"]
        for ctype in ("image/png", "image/jpeg"):
            f = UploadedFile(field_name="file", filename="photo.jpg", content_type=ctype, content=b"just some text\n")
            with self.assertRaises(RpcError) as cm:
                f.validate(allowed_types=allowed)
            self.assertEqual(cm.exception.status, 415)
        png = UploadedFile(field_name="file", filename="a.png", content_type="image/png", content=b"\x89PNG\r\n\x1a\n...")
        png.validate(allowed_types=allowed)
        UploadedFile(field_name="file", filename="a.txt", content_type="text/plain", content=b"hi").validate(allowed_types=allowed)

    def test_dc16_utf8_upload_file_names(self) -> None:
        name = "résumé 😀.txt"
        for disposition in (
            f'form-data; name="file"; filename="{name}"'.encode("utf-8"),
            b"form-data; name=\"file\"; filename=\"fallback.txt\"; filename*=UTF-8''r%C3%A9sum%C3%A9%20%F0%9F%98%80.txt",
        ):
            body = (
                b"--BND\r\nContent-Disposition: " + disposition + b"\r\nContent-Type: text/plain\r\n\r\nhello\r\n"
                b"--BND\r\nContent-Disposition: form-data; name=\"note\"\r\n\r\ncaf\xc3\xa9\r\n--BND--\r\n"
            )
            req = Request.build(method="POST", path="/", headers={"content-type": "multipart/form-data; boundary=BND"}, body=body)
            self.assertEqual(req.file("file").filename, name)
            self.assertEqual(req.params["note"], "café")

    # --- DC-22: errors in pages ----------------------------------------------------------------------------------

    def test_dc22_an_exception_in_a_page_is_an_html_500(self) -> None:
        boom = '@route("/boom")\ndef Boom():\n    raise ValueError("<script>alert(1)</script>")\n    return <p>x</p>\n'
        app = self.app({"ui/pages/boom.lynpy": boom})
        for accept in ("*/*", "text/html"):
            res = call(app, "GET", "/boom", {"accept": accept})
            self.assertEqual(res.status, 500)
            self.assertTrue(res.headers["content-type"].startswith("text/html"), accept)
            self.assertNotIn("<script>alert", res.body_string)
        res = call(app, "GET", "/boom", {"accept": "application/json"})
        self.assertEqual((res.status, res.headers["content-type"][:16]), (500, "application/json"))

    # --- DC-23: RpcError in .lynpy files ---------------------------------------------------------------------------

    def test_dc23_rpc_error_needs_no_import(self) -> None:
        app = self.app({"ui/api/shift.lynpy": ENDPOINTS})
        self.assertEqual(self.get_json(app, "/api/conflict"), (409, {"ok": False, "error": "taken", "data": None}))

    # --- decision 7: deep recursion fails one request -----------------------------------------------------------

    def test_decision7_too_deep_rendering_fails_only_that_request(self) -> None:
        deep = (
            "def Node(n: int):\n    if n <= 0:\n        return <i>leaf</i>\n    return <b><Node n={n - 1} /></b>\n\n"
            '@route("/deep/{depth}")\ndef Deep(depth: int):\n    return <div><Node n={depth} /></div>\n'
        )
        app = self.app({"ui/pages/deep.lynpy": deep})
        srv = DevServer(app, port=0, quiet=True)
        srv.start(background=True)
        self._servers.append(srv)
        base = f"http://127.0.0.1:{srv.port}"

        def status(path: str) -> int:
            try:
                with urllib.request.urlopen(base + path, timeout=30) as res:
                    return res.status
            except urllib.error.HTTPError as exc:
                return exc.code

        self.assertEqual(status("/deep/150"), 200)  # the documented safe depth
        self.assertEqual(status("/deep/100000"), 500)
        self.assertEqual(status("/"), 200)
        res = call(app, "POST", "/_lyn/rpc", RPC_HDRS, "[" * 200_000 + "]" * 200_000)
        self.assertEqual(res.status, 400)
        self.assertEqual(status("/"), 200)


if __name__ == "__main__":
    unittest.main()
