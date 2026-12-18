"""Every Python example in the guides compiles, as `lynpy check` would have it."""

from __future__ import annotations

import os
import re
import textwrap
import unittest

from lyn.compiler.file_compiler import FileCompiler
from lyn.errors import CompileError

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BLOCK_RE = re.compile(r"^([ \t]*)```python[^\n]*\n(.*?)^\1```", re.DOTALL | re.MULTILINE)


class DocsSnippetsTest(unittest.TestCase):
    def test_every_example_compiles(self) -> None:
        problems = []
        count = 0
        files = ["README.md", *(f"docs/{f}" for f in sorted(os.listdir(os.path.join(ROOT, "docs"))) if f.endswith(".md"))]
        for name in files:
            with open(os.path.join(ROOT, name), encoding="utf-8") as fh:
                text = fh.read()
            for m in BLOCK_RE.finditer(text):
                count += 1
                code = textwrap.dedent(m.group(2))
                try:
                    FileCompiler.compile_source(code, file=name)
                except CompileError as exc:
                    line = text.count("\n", 0, m.start(2)) + exc.line
                    problems.append(f"{name}:{line}: {exc.raw_message}")
        self.assertGreater(count, 50)
        self.assertEqual(problems, [])


if __name__ == "__main__":
    unittest.main()
