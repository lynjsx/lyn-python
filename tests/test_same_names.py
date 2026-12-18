"""Two server functions (or embedded components) with one name: an open one must never replace a guarded one."""

from __future__ import annotations

import os
import shutil
import tempfile
import unittest

from lyn.errors import CompileError
from lyn.project import Project

PAGE = "def Index():\n    return <p>home</p>\n"
GUARDED = '@permission("wipe.all")\ndef wipe():\n    return "GUARDED"\n\ndef GuardedBox():\n    return <button onClick={lambda: wipe()}>a</button>\n'
OPEN = 'def wipe():\n    return "OPEN"\n\ndef OpenBox():\n    return <button onClick={lambda: wipe()}>z</button>\n'


class SameNamesTest(unittest.TestCase):
    def project(self, files: dict[str, str]) -> str:
        root = tempfile.mkdtemp(prefix="lyn_same_names_")
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        for name, text in {"ui/pages/index.lynpy": PAGE, **files}.items():
            path = os.path.join(root, name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(text)
        return root

    def problem(self, files: dict[str, str]) -> str:
        try:
            project = Project(self.project(files))
        except CompileError as exc:
            return str(exc)
        self.assertEqual([], project.check())
        return ""

    def test_an_open_function_cannot_replace_a_guarded_one_in_either_order(self) -> None:
        for first, last in ((GUARDED, OPEN), (OPEN, GUARDED)):
            self.assertIn("wipe() is also defined at", self.problem({"ui/api/a.lynpy": first, "ui/api/z.lynpy": last}))

    def test_components_with_one_name_and_different_guards(self) -> None:
        box = "def Box():\n    return <p>box</p>\n"
        self.assertIn("<Box> is also defined at", self.problem({"ui/components/a.lynpy": "@auth\n" + box, "ui/components/z.lynpy": box}))
        self.assertEqual("", self.problem({"ui/components/a.lynpy": box, "ui/components/z.lynpy": box}))

    def test_pages_of_two_folders_and_functions_only_the_server_calls_may_share_a_name(self) -> None:
        helper = "def slug():\n    return 1\n\n"
        self.assertEqual("", self.problem({
            "ui/pages/admin/index.lynpy": "@auth\n" + PAGE,
            "ui/api/a.lynpy": helper + "def A():\n    return <p>{slug()}</p>\n",
            "ui/api/b.lynpy": helper + "def B():\n    return <p>{slug()}</p>\n",
        }))


if __name__ == "__main__":
    unittest.main()
