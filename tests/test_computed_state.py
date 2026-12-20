"""A state() variable that the component's body assigns is computed: it works like the same code with a plain local."""

from __future__ import annotations

import os
import re
import sys
import textwrap
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lyn.compiler.file_compiler import CompiledFile, FileCompiler
from lyn.errors import CompileError
from test_conditions import INC, NODE, SECRET, _Case, component

BOTH = "is computed in the component body and also changed in an event handler"
SHOWN = "\nreturn <p>{x}INC</p>"


def compiled(body: str) -> CompiledFile:
    return FileCompiler.compile_source("def Box(admin=False):\n" + textwrap.indent(body.replace("INC", INC), "    ") + "\n", file="t.lynpy")


# The body, and the same with a plain local
PAIRS = {
    "if/else": ("x = state('low')", "x = 'low'", "if n > 1:\n    x = 'high'\nelse:\n    x = 'low'"),
    "keeps its first value": ("x = state('low')", "x = 'low'", "if n > 1:\n    x = 'high'"),
    "with an annotation": ("x: str = state('low')", "x: str = 'low'", "if n > 1:\n    x = 'high'"),
    "no first value": ("x = state()", "x = None", "if n > 1:\n    x = 'high'"),
    "over several lines": ("x = state(  # é, (\n    (1,\n     2), # )\n)", "x = (1, 2)", "if n > 1:\n    x = (n, 2)"),
    "from its own value": ("x = state(n + 1)", "x = n + 1", "x = x * 2"),
    "a chain": ("x = state(0)\ny = state(0)", "x = 0\ny = 0", "y = n + 1\nif y > 2:\n    x = y * 10"),
}


class ComputedStateTest(unittest.TestCase):
    def test_compiles_to_what_a_plain_local_does(self) -> None:
        for name, (state, plain, rest) in PAIRS.items():
            with self.subTest(name):
                a, b = (compiled(f"n = state(0)\n{first}\n{rest}{SHOWN}") for first in (state, plain))
                self.assertEqual(a.js_code, b.js_code)
                self.assertIn("s.n", re.sub(r"events: \[.*?\]", "", a.js_code))

    def test_without_a_dependency_it_stays_on_the_server(self) -> None:
        cf = compiled("n = state(0)\nx = state('user')\nif admin:\n    x = 'admin'" + SHOWN)
        self.assertNotIn("admin", cf.js_code)
        self.assertNotIn("s.x", cf.js_code)
        # With no other state or handler, the component needs no browser code
        self.assertEqual(compiled("x = state('user')\nif admin:\n    x = 'admin'\nreturn <p>{x}</p>").js_code, "")

    def fails(self, line: int, text: str, body: str) -> None:
        with self.assertRaises(CompileError) as cm:
            compiled(body)
        self.assertEqual(cm.exception.line - 1, line, cm.exception.raw_message)
        self.assertIn(text, cm.exception.raw_message)

    def test_changed_in_both_places(self) -> None:
        start = "n = state(0)\nx = state(1)\nx = n\n"
        for name, rest in {
            "a def": "def reset():\n    x = 0\nreturn <p onClick={reset}>{x}INC</p>",
            "a def in an if": "if n:\n    def reset():\n        x = 0\nreturn <p>{x}INC</p>",
            "a lambda": "reset = lambda: (x := 0)\nreturn <p onClick={reset}>{x}INC</p>",
            "a handler in the markup": "return <p onClick={lambda: (x := x + 1)}>{x}INC</p>",
            "a form input": "return <p>INC<input value={x} onInput={lambda e: (x := e.target.value)} /></p>",
            "markup inside markup": "return <p>INC{[<i onClick={lambda: (x := i)}>{x}</i> for i in range(3)]}</p>",
            "an item of it": "def reset():\n    x['a'] = 0\nreturn <p onClick={reset}>{x}INC</p>",
            "in place": "return <p onClick={lambda: x.append(1)}>{x}INC</p>",
        }.items():
            with self.subTest(name):
                self.fails(3, f'state variable "x" {BOTH}', start + rest)

    def test_another_variable_with_the_same_name(self) -> None:
        for handler in ("lambda x: (x := 3)", "lambda: (n := len([x for x in range(3)]))"):
            with self.subTest(handler):
                compiled(f"n = state(0)\nx = state(1)\nx = n\nreturn <p onClick={{{handler}}}>{{x}}INC</p>")

    def test_shared_values_are_still_not_assigned_in_the_body(self) -> None:
        for declared in ("x = context('k', 0)", "x = live('ch', 0)", "x, status = call('/api')"):
            with self.subTest(declared):
                self.fails(3, "x is state, so the component's body can't assign it", f"n = state(0)\n{declared}\nx = 1{SHOWN}")


@unittest.skipIf(NODE is None, "node not installed")
class ComputedStateInTheBrowserTest(_Case):
    def test_the_browser_recomputes_it(self) -> None:
        for name, (state, plain, rest) in PAIRS.items():
            with self.subTest(name):
                seen, same = (self.follows(f"n = state(start)\n{first}\n{rest}{SHOWN}") for first in (state, plain))
                self.assertEqual(seen, same)
                self.assertNotEqual(re.sub("<button.*", "", seen[0]), re.sub("<button.*", "", seen[3]))

    def test_the_server_renders_it(self) -> None:
        app = self.app(component("n = state(start)\nx = state('low')\nif n > 2:\n    x = 'high'" + SHOWN))
        self.assertIn("low", self.server(app, "n=0"))
        self.assertIn("high", self.server(app, "n=3"))

    def test_the_server_decides_what_a_guest_gets(self) -> None:
        for declared in ("x = state('none')", "x = 'none'"):
            with self.subTest(declared):
                app = self.app(component(f"n = state(start)\n{declared}\nif n > 0 and admin:\n    x = secret" + SHOWN))
                self.assertNotIn(SECRET, self.get(app, "n=1&admin=0").body_string)
                self.assertIn("none", self.drive(app, "n=0&admin=0", ["b"])[1]["html"])
                self.assertIn(SECRET, self.drive(app, "n=0&admin=1", ["b"])[1]["html"])

    def test_the_documented_example(self) -> None:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "docs", "components.md"), encoding="utf-8") as fh:
            (example,) = re.findall(r"```python\n(def Counter\(\):.*?)```", fh.read(), re.S)
        app = self.app(example.replace("<button ", '<button id="b" ') + "\ndef Index():\n    return <main><Counter /></main>\n")
        seen = [step["html"] for step in self.drive(app, "", ["b"] * 3)]
        self.assertEqual(["high" in html for html in seen], [False, False, False, True])


if __name__ == "__main__":
    unittest.main()
