"""What LYN_ENV and APP_ENV may be called, and how a value is read from .env: a mistake there must not open development."""

from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock

from lyn import Env


class EnvNamesTest(unittest.TestCase):
    def setUp(self) -> None:
        clean = mock.patch.dict(os.environ)
        clean.start()
        self.addCleanup(clean.stop)
        self.addCleanup(Env.reset_loaded)
        self.addCleanup(Env._said.clear)
        Env._said.clear()
        for key in ("LYN_ENV", "APP_ENV"):
            os.environ.pop(key, None)

    def test_the_names_of_development(self) -> None:
        self.assertFalse(Env.is_production())
        for name in ("development", "dev", "local", "test", "testing", " Local ", "TESTING", "  "):
            os.environ["APP_ENV"] = name
            self.assertFalse(Env.is_production(), name)
            self.assertIsNone(Env.unknown_stage(), name)

    def test_every_other_name_is_production(self) -> None:
        for name in ("production", "prod", " PROD "):
            os.environ["APP_ENV"] = name
            with self.assertNoLogs("lyn"):
                self.assertTrue(Env.is_production(), name)
        for name in ("staging", "prodution", "live", "local2", '"local"', "0", "ｌocal"):
            os.environ["APP_ENV"] = name
            with self.assertLogs("lyn", "WARNING") as said:
                self.assertTrue(Env.is_production(), name)
                self.assertTrue(Env.is_production(), name)
            self.assertEqual(len(said.output), 1, name)
            self.assertIn("counts as production", said.output[0])

    def test_the_note_names_the_variable_and_stays_one_short_line(self) -> None:
        os.environ["LYN_ENV"] = "stag\ning" + "x" * 500
        note = Env.unknown_stage() or ""
        self.assertTrue(note.startswith("LYN_ENV=stag?ingx"))
        self.assertNotIn("\n", note)
        self.assertLess(len(note), 200)

    def test_lyn_env_goes_before_app_env(self) -> None:
        os.environ.update(LYN_ENV="staging", APP_ENV="local")
        self.assertTrue(Env.is_production())
        os.environ.update(LYN_ENV="local", APP_ENV="production")
        self.assertFalse(Env.is_production())
        os.environ.update(LYN_ENV=" ", APP_ENV="production")  # set, but empty
        self.assertTrue(Env.is_production())

    def read(self, value: str) -> str:
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, ".env")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(f"APP_ENV={value}\n")
            return Env.load(path, overwrite=True)["APP_ENV"]

    def test_a_comment_after_a_quoted_value(self) -> None:
        for value in ('"production" # live', "'production'\t# the \"live\" one", '"production"  #', "production # it's live", ' "production" '):
            self.assertEqual(self.read(value), "production", value)
            self.assertTrue(Env.is_production(), value)

    def test_what_belongs_to_the_value_stays(self) -> None:
        for value, read in (
            ('"a # b"', "a # b"), ("'a # b' # c", "a # b"), ('"a \\" # b" # c', 'a " # b'), ("a#b", "a#b"), ('"a"#b', '"a"#b'),
            ('"say "hi" now"', 'say "hi" now'), ('"', '"'), ('"open', '"open'), ('""', ""), ("'C:\\dir\\' # c", "C:\\dir\\"),
            ('"a" and "b"', 'a" and "b'),
        ):
            self.assertEqual(self.read(value), read, value)


if __name__ == "__main__":
    unittest.main()
