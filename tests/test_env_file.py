"""How APP_ENV and other values are read from a .env file: a mistake there must not run a live server as development."""

from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock

from lyn import Env


class EnvFileTest(unittest.TestCase):
    def setUp(self) -> None:
        clean = mock.patch.dict(os.environ)
        clean.start()
        self.addCleanup(clean.stop)
        self.addCleanup(Env.reset_loaded)
        for key in ("LYN_ENV", "APP_ENV"):
            os.environ.pop(key, None)

    def read(self, text: str) -> str | None:
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, ".env")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(text)
            return Env.load(path, overwrite=True).get("APP_ENV")

    def test_a_comment_after_a_quoted_value(self) -> None:
        for value in ('"production" # live', "'production'\t# the \"live\" one", '"production"  #', "production # it's live", ' "production" '):
            with self.subTest(value):
                self.assertEqual(self.read(f"APP_ENV={value}\n"), "production")
                self.assertTrue(Env.is_production())

    def test_a_byte_order_mark_and_blanks_around_the_equals_sign(self) -> None:
        for text in ("\ufeffAPP_ENV=production\n", 'APP_ENV = "production" # live\n', "export APP_ENV\t=\tproduction\n", '\ufeff APP_ENV = \'production\'\r\n'):
            with self.subTest(text):
                os.environ.pop("APP_ENV", None)
                self.assertEqual(self.read(text), "production")
                self.assertTrue(Env.is_production())

    def test_what_belongs_to_the_value_stays(self) -> None:
        for value, read in (
            ('"a # b"', "a # b"), ("'a # b' # c", "a # b"), ('"a \\" # b" # c', 'a " # b'), ("a#b", "a#b"), ('"a"#b', '"a"#b'),
            ('"say "hi" now"', 'say "hi" now'), ('"', '"'), ('"open', '"open'), ('""', ""), ("'C:\\dir\\' # c", "C:\\dir\\"),
            ('"a" and "b"', 'a" and "b'),
        ):
            with self.subTest(value):
                self.assertEqual(self.read(f"APP_ENV={value}\n"), read)


if __name__ == "__main__":
    unittest.main()
