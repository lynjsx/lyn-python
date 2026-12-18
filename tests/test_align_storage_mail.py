"""Storage and mail: S3 paths on custom endpoints, and no mail lost silently in production."""

from __future__ import annotations

import http.server
import os
import tempfile
import threading
import unittest
import urllib.parse
from typing import Any
from unittest.mock import patch

from lyn import Mail, Storage
from lyn.storage import S3Disk


class FakeS3(http.server.BaseHTTPRequestHandler):
    """Keeps objects by path, and what it was asked."""

    objects: dict[str, bytes]
    seen: list[tuple[str, str]]

    def _answer(self, status: int, body: bytes = b"") -> None:
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _path(self) -> str:
        path = urllib.parse.urlsplit(self.path).path
        self.seen.append((self.command, path))
        return path

    def do_PUT(self) -> None:
        self.objects[self._path()] = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self._answer(200)

    def do_GET(self) -> None:
        path = self._path()
        self._answer(200, self.objects[path]) if path in self.objects else self._answer(404)

    def do_DELETE(self) -> None:
        self.objects.pop(self._path(), None)
        self._answer(204)

    def log_message(self, format: str, *args: Any) -> None:
        pass


class S3EndpointTest(unittest.TestCase):
    KEYS = {"bucket": "assets", "access_key": "AK", "secret_key": "SK", "region": "us-east-1"}

    def setUp(self) -> None:
        self.handler = type("Handler", (FakeS3,), {"objects": {}, "seen": []})
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), self.handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def test_a_custom_endpoint_gets_the_bucket_in_the_path(self) -> None:
        disk = S3Disk(endpoint=self.url, **self.KEYS)
        disk.put("a/b.txt", "hello")
        self.assertEqual(self.handler.seen, [("PUT", "/assets/a/b.txt")])
        self.assertEqual(disk.get("a/b.txt"), b"hello")
        self.assertEqual(urllib.parse.urlsplit(disk.signed_url("a/b.txt")).path, "/assets/a/b.txt")

    def test_an_endpoint_that_names_the_bucket_already_keeps_its_url(self) -> None:
        for endpoint in ("https://s3.example/assets", "https://s3.example/assets/", "https://assets.s3.example"):
            path = urllib.parse.urlsplit(S3Disk(endpoint=endpoint, **self.KEYS).signed_url("k.txt")).path
            self.assertEqual(path, "/assets/k.txt" if "example/" in endpoint else "/k.txt", endpoint)

    def test_path_style_can_be_chosen(self) -> None:
        cdn = S3Disk(endpoint="https://files.example", path_style=False, **self.KEYS)
        self.assertTrue(cdn.signed_url("k.txt").startswith("https://files.example/k.txt?"))
        aws = S3Disk(path_style=True, **self.KEYS)
        self.assertTrue(aws.signed_url("k.txt").startswith("https://s3.us-east-1.amazonaws.com/assets/k.txt?"))
        self.assertTrue(S3Disk(**self.KEYS).signed_url("k").startswith("https://assets.s3.us-east-1.amazonaws.com/k?"))


class MailDefaultTest(unittest.TestCase):
    def setUp(self) -> None:
        Mail.reset()

    def tearDown(self) -> None:
        Mail.reset()

    def test_production_without_a_driver_says_so(self) -> None:
        with patch.dict(os.environ, {"LYN_ENV": "production"}):
            with self.assertRaisesRegex(RuntimeError, r"Mail\.use"):
                Mail.deliver(to="a@b.c", subject="Hi", text="x")
            Mail.fake()
            self.assertTrue(Mail.deliver(to="a@b.c", subject="Hi", text="x"))

    def test_development_keeps_messages_in_memory(self) -> None:
        with patch.dict(os.environ, {"LYN_ENV": "development"}):
            Mail.deliver(to="a@b.c", subject="Hi", text="x")
            self.assertEqual(Mail.driver().sent[0].subject, "Hi")


if __name__ == "__main__":
    unittest.main()
