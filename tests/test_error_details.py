"""What an error tells, and whom (lyn/error_details.py): its message, class, place and code are for the developer's own
browser. Everybody else reads what production says. And the place is the line of the .lynpy file (compiler/py_emitter.py)."""

from __future__ import annotations

import html
import json
import logging
import os
import re
import sys
import unittest
from typing import Any
from unittest.mock import patch

from devtools_base import DevtoolsCase, Studio, call, data
from lyn import App, Config, Project
from lyn.compiler.file_compiler import FileCompiler
from lyn.compiler.py_emitter import compile_module
from lyn.env import Env
from lyn.errors import CompileError
from lyn.http.request import Request

# Every `boom(n, at)` raises when it is asked to: the numbers below are found in the text, with their lines
PAGE = '''def boom(n, at):
    if n == at:
        raise ValueError(f"at {n}")
    return n


def Card(
    title: str,
    at: int = 0,
):
    a = boom(1, at)  # L14
    b = [
        boom(2, at),  # L16
        boom(3, at),  # L17
    ]
    box = (
        <div
            class="x"
            title={title}
        >
            <p>one</p>

            <b>{boom(4, at)}</b>
            <b
                title={boom(5, at)}
            >x</b>
        </div>
    )
    c = boom(6, at)  # L32
    text = """
    many
    lines
    """
    d = boom(7, at)  # L37
    if at == 8:
        e = boom(8, at)  # L39
    for i in range(1):
        f = boom(9, at)  # L41
    try:
        g = boom(10, at)  # L43
    finally:
        h = boom(11, at)  # L45
    return (
        <section>
            {box}
            {[
                <i>{boom(12, at)}</i>
                for _ in range(1)
            ]}
            {boom(13, at) if at == 13 else <u>{boom(14, at)}</u>}
        </section>
    )


def Multi(at, show=True):
    n = state(boom(17, at))
    m = state([
        1,
        boom(18, at),
    ])
    if (at == 19
            and boom(19, at)):
        return <p>no</p>
    elif at == 20 and boom(20, at):
        return <p>nope</p>

    def helper(
        x,
        y=1,
    ):
        z = 1
        return boom(x, at)

    def change(e):
        n = 2
        if at == 22:
            raise ValueError("at 22")

    helper(21)
    if at == 22:
        change(None)
    rows = [
        <li
            key={i}
        >
            {boom(23, at)}
        </li>
        for i in range(1)
    ]
    after = boom(24, at)
    with open("/dev/null") as fh:
        for q in range(1):
            boom(25, at)
            if at == 26:
                boom(26, at); return <p>x</p>
    return (
        <div onClick={change}>
            {n}
            {rows if show else
                boom(30, at)}
            <Card title={"x"} at={0}>
                {
                    # a note
                    boom(27, at)
                }
            </Card>
            <p>{boom(28, at)}</p>
            <textarea
                value={
                    boom(29, at)
                }
            />
        </div>
    )


def Index(at: int):
    n = state(0)
    return (
        <main>
            <button
                onClick={lambda e: n.set(1)}
            >
                {n}
            </button>
            <Card
                title="x"
                at={at}
            />
            {boom(15, at)}
            <Multi at={at} />
            <Card title={
                str(boom(16, at))
            } />
        </main>
    )
'''

FAIL = 'raise RuntimeError("no route to mysql://app:" + "1@te-rc3S"[::-1] + "@db.example/shop")  # the-source-line'
SHOWN = "no route to mysql://••••••••@db.example/shop"
DETAILS = ("no route to", "RuntimeError", "the-source-line", ".lynpy", "db.example", "S3cr")
FILES = {
    "ui/pages/boom.lynpy": f"def Boom():\n    a = 1\n    {FAIL}\n    return <p>never</p>\n",
    "ui/pages/index.lynpy": f"def save(n: int):\n    {FAIL}\n\n\ndef Index():\n    n = state(0)\n\n    def go(e):\n        n = save(1)\n\n    return <button onClick={{go}}>{{n}}</button>\n",
    "ui/api/fail.lynpy": f"from lyn import RpcError, route\n\n\n@route(\"/api/fail\")\ndef fail():\n    {FAIL}\n\n\n@route(\"/api/gone\")\ndef gone():\n    raise RpcError(\"It is sold out\", 409)\n",
}
RPC = {"x-lyn-rpc": "1", "origin": "http://localhost:8080"}
ELSEWHERE: tuple[tuple[str, dict[str, str]], ...] = (
    ("192.0.2.7", {}), ("192.0.2.7", {"x-forwarded-for": "127.0.0.1"}), ("127.0.0.1", {"x-forwarded-for": "192.0.2.7"}), ("127.0.0.1", {"cf-connecting-ip": "192.0.2.7"}), ("", {}),
)  # fmt: skip


class WhomTest(DevtoolsCase):
    def asked(self, app: App) -> list[tuple[str, Any]]:
        """What is asked, and what the developer reads."""
        save = {"fn": "save", "args": [1]}
        page = {"accept": "text/html"}
        return [
            ("the page", lambda who, more: call(app, "GET", "/boom", {**page, **more}, peer=who)),
            ("the page as JSON", lambda who, more: call(app, "GET", "/boom", {"accept": "application/json", **more}, peer=who)),
            ("a server function", lambda who, more: call(app, "POST", "/_lyn/rpc", {**RPC, **more}, save, peer=who)),
            ("a batch", lambda who, more: call(app, "POST", "/_lyn/rpc", {**RPC, **more}, {"batch": [save]}, peer=who)),
            ("an endpoint", lambda who, more: call(app, "GET", "/api/fail", more, peer=who)),
        ]

    def test_the_developer_reads_what_went_wrong(self) -> None:
        for what, ask in self.asked(self.app(files=FILES)):
            for peer in ("127.0.0.1", "::1"):
                with self.subTest(what, peer=peer):
                    res = ask(peer, {})
                    text = html.unescape(res.body_string) if what == "the page" else json.dumps(data(res), ensure_ascii=False)
                    self.assertEqual(res.status, 200 if what == "a batch" else 500)
                    self.assertIn(SHOWN, text)
                    self.assertNotIn("S3cr", text)
                    file, line = {"a server function": ("index", 2), "a batch": ("index", 2), "an endpoint": ("fail", 6)}.get(what, ("boom", 3))
                    if what == "the page":
                        self.assertIn(f"RuntimeError: {SHOWN}\n\nui/pages/boom.lynpy:3 in Boom\n", text)
                        self.assertRegex(text, r">    3 \|     raise RuntimeError.*the-source-line")
                        self.assertIn("     2 |     a = 1", text)
                        self.assertIn("  ui/pages/boom.lynpy:3 Boom\n", text.partition("Stack, the last call first")[2])
                    else:
                        out = data(res)
                        out = out["results"][0] if what == "a batch" else out
                        self.assertEqual({k: out[k] for k in ("ok", "error", "exception", "line")}, {"ok": False, "error": SHOWN, "exception": "RuntimeError", "line": line})
                        self.assertTrue(out["file"].endswith(f"/{file}.lynpy"), out["file"])

    def test_everybody_else_reads_nothing_of_it(self) -> None:
        app = self.app(files=FILES)
        app.studio(guard=lambda request: True)  # (whom a guard lets into Studio is still somebody else here)
        for what, ask in self.asked(app):
            for who, more in ELSEWHERE:
                with self.subTest(what, who=who, more=more):
                    res = ask(who, more)
                    for detail in DETAILS:
                        self.assertNotIn(detail, res.body_string)
                    if what == "the page":
                        self.assertEqual(res.status, 500)
                        self.assertIn("<title>Lyn error</title>", res.body_string)
                        self.assertIn("in the terminal of the development server", res.body_string)
                    elif what == "a batch":
                        self.assertEqual(data(res)["results"], [{"ok": False, "status": 500, "error": "Internal Server Error"}])
                    else:
                        self.assertEqual((res.status, data(res)), (500, {"ok": False, "error": "Internal Server Error"}))

    def test_production_says_nothing_to_anybody(self) -> None:
        for lyn_json, hot in (({"debug": False}, True), ({}, False)):
            for what, ask in self.asked(self.app(lyn_json, files=FILES, hot=hot)):
                with self.subTest(what, lyn_json=lyn_json):
                    text = ask("127.0.0.1", {}).body_string
                    self.assertIn("Internal Server Error", text)
                    for detail in (*DETAILS, "terminal"):
                        self.assertNotIn(detail, text)

    def test_the_terminal_and_the_profiler_have_it(self) -> None:
        app = self.app(files=FILES)
        logging.getLogger("lyn").setLevel(logging.ERROR)
        for what, ask in self.asked(app):
            with self.subTest(what), self.assertLogs("lyn", "ERROR") as logged:
                ask("192.0.2.7", {})
                self.assertIn("RuntimeError: no route to", logged.output[0])
        logging.getLogger("lyn").setLevel(logging.CRITICAL)
        errors = [e["error"] for e in Studio(app).get("profiler")["entries"]]
        self.assertEqual(errors[-1], f"RuntimeError: {SHOWN} (ui/pages/boom.lynpy:3)")
        self.assertEqual(errors[0], f"RuntimeError: {SHOWN} (ui/api/fail.lynpy:6)")

    def test_folders_behind_links(self) -> None:
        """The project, its cache or both reached through a link, as macOS's /var is one and releases share a storage folder."""
        real, links = self.root, self.folder()
        self.app(files=FILES)
        os.mkdir(os.path.join(links, "cache"))
        os.symlink(real, os.path.join(links, "current"))
        os.symlink(os.path.join(links, "cache"), os.path.join(links, "shared"))
        for root, cache in ((real, os.path.join(links, "shared")), (os.path.join(links, "current"), ".lyn-cache"), (os.path.join(links, "current"), os.path.join(links, "shared"))):
            for _again in range(2):  # (compiled now, and loaded from the cache)
                self.write("lyn.json", json.dumps({"cache": cache}))
                app = App(Project(Config.load_file(root))).hot()
                with self.subTest(root=root, cache=cache):
                    page = html.unescape(call(app, "GET", "/boom", {"accept": "text/html"}).body_string)
                    self.assertIn(f"RuntimeError: {SHOWN}\n\nui/pages/boom.lynpy:3 in Boom\n", page)
                    self.assertIn("  ui/pages/boom.lynpy:3 Boom\n", page)
                    out = data(call(app, "GET", "/api/fail"))
                    self.assertEqual((out["file"], out["line"]), ("ui/api/fail.lynpy", 6))
                    logging.getLogger("lyn").setLevel(logging.ERROR)
                    with self.assertLogs("lyn", "ERROR") as logged:
                        call(app, "GET", "/api/fail")
                    logging.getLogger("lyn").setLevel(logging.CRITICAL)
                    self.assertIn("ui/api/fail.lynpy\", line 6", logged.output[0])

    def test_what_an_app_says_to_its_visitors_is_the_same_for_all(self) -> None:
        app = self.app(files=FILES)
        for who in ("127.0.0.1", "192.0.2.7"):
            res = call(app, "GET", "/api/gone", peer=who)
            self.assertEqual((res.status, data(res)["error"]), (409, "It is sold out"))
            res = call(app, "POST", "/_lyn/rpc", RPC, {"fn": "save", "args": ["x"]}, peer=who)
            self.assertEqual((res.status, "exception" in data(res)), (400, False))

    def test_a_file_that_does_not_compile(self) -> None:
        app = self.app()
        self.write("ui/pages/broken.lynpy", "def Broken():\n    return <main><p>no-route</main>\n")
        for headers in ({"accept": "text/html"}, {"x-lyn-navigate": "1"}):
            res = call(app, "GET", "/broken", headers)
            text = html.unescape(res.body_string)
            self.assertIn("Compile error: ", text)
            self.assertIn("ui/pages/broken.lynpy:2", text)
            self.assertIn(">    2 |     return <main><p>no-route</main>", text)
            for who, more in ELSEWHERE:
                body = call(app, "GET", "/broken", {**headers, **more}, peer=who).body_string
                self.assertIn("in the terminal of the development server", body)
                for detail in ("no-route", ".lynpy", "Compile error", self.root):
                    self.assertNotIn(detail, body)

    def test_an_error_with_little_to_tell(self) -> None:
        app = self.app(files={"ui/pages/index.lynpy": "class Odd(Exception):\n    pass\n\n\ndef Index():\n    raise Odd\n", "ui/api/x.lynpy": 'from lyn import route\n\n\n@route("/api/x")\ndef x():\n    raise KeyError\n'})
        self.assertIn("<pre", call(app, "GET", "/", {"accept": "text/html"}).body_string)
        self.assertEqual(data(call(app, "GET", "/api/x"))["error"], "KeyError")
        # An error outside the app's own code, and one whose file is gone
        from lyn import error_details

        config, request = app.project.config, Request.build()
        try:
            json.loads("{")
        except ValueError as exc:
            page = html.unescape(error_details.page(exc, config, request))
            self.assertIn("test_error_details.py", page)
            self.assertRegex(page, r"decoder.py:\d+ in ")
        self.assertIn("Internal Server Error", error_details.page(ValueError("x"), None, request))
        page = html.unescape(error_details.page(CompileError("x", os.path.join(self.root, "gone.lynpy"), 3), config, request))
        self.assertIn("gone.lynpy:3", page)
        self.assertNotIn(" | ", page)
        self.assertEqual(error_details.fields(ValueError("x"), None, request), {"error": "Internal Server Error"})
        self.assertEqual(error_details.fields(ValueError("x"), config, None), {"error": "Internal Server Error"})
        self.assertEqual(error_details.fields(ValueError("x"), config, request), {"error": "x", "exception": "ValueError"})

    def test_a_library_that_fails_is_told_by_the_line_that_called_it(self) -> None:
        library = ".venv/lib/python/site-packages/odd_library.py"
        app = self.app(files={
            library: "def work():\n    raise ValueError('from the library')\n",
            "ui/pages/index.lynpy": "def Index():\n    import odd_library\n\n\n    odd_library.work()\n    return <p>never</p>\n",
            "ui/pages/other.lynpy": "import json\n\n\ndef Other():\n    json.loads('{')\n    return <p>never</p>\n",
        })  # fmt: skip
        self.addCleanup(sys.modules.pop, "odd_library", None)
        with patch.object(sys, "path", [os.path.join(self.root, os.path.dirname(library)), *sys.path]):
            for path, place in (("/", "ui/pages/index.lynpy:5 in Index"), ("/other", "ui/pages/other.lynpy:5 in Other")):
                told = html.unescape(call(app, "GET", path, {"accept": "text/html"}).body_string)
                self.assertIn(f"\n\n{place}\n\n", told)

    def test_secrets_of_the_env_file(self) -> None:
        self.write(".env", "MAIL_PASSWORD=hunter2-mail\n")
        app = self.app(files={"ui/pages/index.lynpy": 'import os\n\n\ndef Index():\n    password = "hunter2-code"\n    raise ValueError("login with " + os.environ["MAIL_PASSWORD"] + " failed")\n'})
        with patch.dict(os.environ):
            Env.load(os.path.join(self.root, ".env"))
            text = html.unescape(call(app, "GET", "/", {"accept": "text/html"}).body_string)
        self.assertIn("ValueError: login with •••••••• failed", text)
        self.assertNotIn("hunter2-mail", text)


class LinesTest(DevtoolsCase):
    def test_every_statement_has_its_line(self) -> None:
        """In a component, in what it calls, between and after markup of several lines, and in the markup itself."""
        where = {int(n): i for i, line in enumerate(PAGE.split("\n"), start=1) for n in re.findall(r"(?:boom\(|at )(\d+)(?:, at\)|\")", line)}
        where[21] = next(i for i, line in enumerate(PAGE.split("\n"), start=1) if "boom(x, at)" in line)
        app = self.app(files={"ui/pages/index.lynpy": PAGE})
        self.assertGreaterEqual(len(where), 29)
        for n, line in where.items():
            if n == 30:
                continue  # (its branch isn't taken)
            with self.subTest(n):
                text = html.unescape(call(app, "GET", f"/{n}", {"accept": "text/html"}).body_string)
                self.assertIn(f"ValueError: at {n}\n", text)
                self.assertRegex(text.partition("Stack, the last call first")[2], rf"\A\n(  ui/pages/index.lynpy:\d+ boom\n)?  ui/pages/index.lynpy:{line} ")
        self.assertEqual(call(app, "GET", "/0").status, 200)

    def compiled(self, source: str) -> dict[str, Any]:
        out = FileCompiler.compile_source(source, "/app/ui/x.lynpy")
        names: dict[str, Any] = {}
        exec(compile_module(out.python_code, "/app/ui/x.lynpy"), names)
        return names

    def test_texts_of_several_lines_stay_as_they_are(self) -> None:
        for text in ("one\n  two\nthree", "one\n        two\n\n   three\n", "\n", "a\x0cb\u2028c\n d"):
            for indent in ("    ", "\t"):
                source = f"def t():\n{indent}a = \"\"\"{text}\"\"\"\n{indent}if a:\n{indent * 2}b = [\"\"\"{text}\"\"\",\n1]\n{indent}return a, b\n\n\nc = \"\"\"{text}\"\"\"\n"
                with self.subTest(text, indent=indent):
                    names = self.compiled(source)
                    self.assertEqual((names["t"](), names["c"]), ((text, [text, 1]), text))
        page = self.compiled('def P(children=None):\n    return (\n        <pre>{"""a\n  b\nc"""}</pre>\n    )\n')["P"]()
        self.assertEqual(str(page), "<pre>a\n  b\nc</pre>")

    def test_markup_of_several_lines_in_a_variable(self) -> None:
        for indent in ("    ", ""):
            source = f"def A():\n    b = (\n{indent}<div\n{indent}  id={{\n   str(1)\n}}>\n\n{indent}<p>one</p>\n{indent}</div>\n    )\n    c = [\n    <i>\n x</i>, 2]\n    if (b\n and c):\n        return b\n    return c\n"
            with self.subTest(indent=indent):
                self.assertEqual(str(self.compiled(source)["A"]()), '<div id="1"><p>one</p></div>')


if __name__ == "__main__":
    unittest.main()
