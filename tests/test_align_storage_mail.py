"""Storage and mail: S3 paths on custom endpoints, and no mail lost silently in production."""

from __future__ import annotations

import http.server
import json
import os
import tempfile
import threading
import unittest
import urllib.parse
from typing import Any
from unittest.mock import patch

from lyn import App, AppTester, Auth, Config, Mail, Project, Queue, Storage, UploadedFile
from lyn.storage import S3Disk


PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 16


class FakeS3(http.server.BaseHTTPRequestHandler):
    """Keeps objects by path, and what it was asked."""

    objects: dict[str, bytes]
    seen: list[tuple[str, str]]
    types: list[str]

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
        self.types.append(self.headers.get("Content-Type") or "")
        self.objects[self._path()] = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self._answer(200)

    def do_GET(self) -> None:
        path = self._path()
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(self.path).query, keep_blank_values=True))
        if query.get("list-type") == "2":
            self._answer(200, self._listing(path.rstrip("/") + "/", query))
            return
        self._answer(200, self.objects[path]) if path in self.objects else self._answer(404)

    do_HEAD = do_GET

    def _listing(self, bucket: str, query: dict[str, str]) -> bytes:
        """Two keys a page, as S3 answers ListObjectsV2."""
        keys = [k[len(bucket):] for k in sorted(self.objects) if k.startswith(bucket + query["prefix"])]
        start = int(query.get("continuation-token", "0"))
        page, more = keys[start : start + 2], len(keys) > start + 2
        items = "".join(f"<Contents><Key>{k}</Key><Size>1</Size></Contents>" for k in page)
        nxt = f"<NextContinuationToken>{start + 2}</NextContinuationToken>" if more else ""
        return (
            '<?xml version="1.0"?><ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
            f"<IsTruncated>{str(more).lower()}</IsTruncated>{nxt}{items}</ListBucketResult>"
        ).encode()

    def do_DELETE(self) -> None:
        self.objects.pop(self._path(), None)
        self._answer(204)

    def log_message(self, format: str, *args: Any) -> None:
        pass


class S3EndpointTest(unittest.TestCase):
    KEYS = {"bucket": "assets", "access_key": "AK", "secret_key": "SK", "region": "us-east-1"}

    def setUp(self) -> None:
        self.handler = type("Handler", (FakeS3,), {"objects": {}, "seen": [], "types": []})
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


    def test_list_exists_and_size(self) -> None:
        disk = S3Disk(endpoint=self.url, **self.KEYS)
        for key in ("docs/a.txt", "docs/b c.txt", "docs/sub/é.txt", "docs2/x.txt", "top.txt"):
            disk.put(key, "12345")
        self.assertEqual(disk.list("docs"), ["docs/a.txt", "docs/b c.txt", "docs/sub/é.txt"])
        self.assertEqual(len(disk.list()), 5)
        self.assertEqual((disk.exists("top.txt"), disk.size("top.txt")), (True, 5))
        self.assertEqual((disk.exists("nope"), disk.size("nope")), (False, None))
        with self.assertRaises(ValueError):
            disk.list("../other")

    def test_an_upload_is_stored_with_the_type_of_its_content(self) -> None:
        Storage.register("s3", S3Disk(endpoint=self.url, **self.KEYS))
        self.addCleanup(Storage.reset)
        png = UploadedFile(field_name="f", filename="evil.html", content_type="text/html", content=PNG)
        key = png.store("avatars", disk="s3")
        self.assertRegex(key, r"\Aavatars/[0-9a-f]{32}\.png\Z")
        self.assertEqual(self.handler.objects[f"/assets/{key}"], PNG)
        self.assertEqual(self.handler.types[-1], "image/png")
        self.assertIn("X-Amz-Signature=", Storage.temporary_url(key, disk="s3"))


class TemporaryUrlTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(Storage.reset)
        self.addCleanup(Auth.reset)
        Auth.set_secret("k" * 40)
        self.disk = Storage.register("local", Storage.LocalDisk(root=os.path.join(self.tmp.name, "files")))
        self.http = AppTester(App(Project(Config(root=self.tmp.name))))

    def test_the_app_serves_a_stored_upload_until_the_link_expires(self) -> None:
        key = UploadedFile(field_name="f", filename="a.png", content_type="image/png", content=PNG).store("pics")
        url = Storage.temporary_url(key, expires=60)
        res = self.http.get(url).assert_ok()
        self.assertEqual(res.header("content-type"), "image/png")
        self.assertTrue(res.header("content-disposition").startswith("inline"))
        self.assertIn("private", res.header("cache-control"))
        self.http.get(Storage.temporary_url(key, expires=-1)).assert_status(404)
        self.http.get(url.split("?")[0]).assert_status(404)
        self.http.get(url[:-1] + ("0" if url[-1] != "0" else "1")).assert_status(404)

    def test_a_link_is_for_one_file_on_one_disk(self) -> None:
        Storage.register("private", Storage.LocalDisk(root=os.path.join(self.tmp.name, "private")))
        for disk in ("local", "private"):
            Storage.disk(disk).put("a b/é.txt", disk)
            Storage.disk(disk).put("other.txt", disk)
        url = Storage.temporary_url("a b/é.txt")
        self.assertEqual(self.http.get(url).assert_ok().body, "local")
        self.http.get(url.replace("/local/", "/private/")).assert_status(404)
        self.http.get(url.replace("a%20b/%C3%A9.txt", "other.txt")).assert_status(404)
        with self.assertRaises(ValueError):
            Storage.temporary_url("../secret")

    def test_html_and_svg_are_downloads(self) -> None:
        for name in ("x.html", "x.svg", "x.xml", "x.js"):
            self.disk.put(name, "<script>alert(1)</script>")
            res = self.http.get(Storage.temporary_url(name)).assert_ok()
            self.assertTrue(res.header("content-disposition").startswith("attachment"), name)
            self.assertIn("sandbox", res.header("content-security-policy"))

    def test_size(self) -> None:
        self.disk.put("a.txt", "abc")
        self.assertEqual((self.disk.size("a.txt"), self.disk.size("b.txt")), (3, None))


class MailApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self.addCleanup(Mail.reset)
        self.calls: list[tuple[str, dict[str, str], str]] = []
        self.answer = (200, "{}")
        patcher = patch("lyn._http.send", lambda m, url, h, b, timeout: (self.calls.append((url, h, b)), self.answer)[1])
        patcher.start()
        self.addCleanup(patcher.stop)

    def send(self, **opts: Any) -> tuple[str, dict[str, str], str]:
        Mail.use(Mail.HttpApiDriver(api_key="KEY", **opts))
        Mail.deliver(to=["a@b.c", "Bo <b@b.c>"], from_addr="me@x.io", subject="Hi", html="<p>é</p>", headers={"X-A": "1"})
        return self.calls[-1]

    def test_resend(self) -> None:
        url, headers, body = self.send(provider="resend")
        self.assertEqual((url, headers["authorization"]), ("https://api.resend.com/emails", "Bearer KEY"))
        self.assertEqual(json.loads(body), {
            "from": "me@x.io", "to": ["a@b.c", "Bo <b@b.c>"], "subject": "Hi", "html": "<p>é</p>", "headers": {"X-A": "1"},
        })

    def test_postmark(self) -> None:
        url, headers, body = self.send(provider="postmark")
        self.assertEqual((url, headers["x-postmark-server-token"]), ("https://api.postmarkapp.com/email", "KEY"))
        self.assertEqual(json.loads(body)["To"], "a@b.c, Bo <b@b.c>")
        self.assertEqual(json.loads(body)["Headers"], [{"Name": "X-A", "Value": "1"}])

    def test_mailgun(self) -> None:
        url, headers, body = self.send(provider="mailgun", domain="mg.x.io")
        self.assertEqual(url, "https://api.mailgun.net/v3/mg.x.io/messages")
        self.assertEqual(headers["authorization"], "Basic YXBpOktFWQ==")
        form = urllib.parse.parse_qsl(body)
        self.assertEqual([v for k, v in form if k == "to"], ["a@b.c", "Bo <b@b.c>"])
        self.assertIn(("h:X-A", "1"), form)

    def test_a_refused_message_raises(self) -> None:
        self.answer = (422, "bad sender")
        with self.assertRaisesRegex(RuntimeError, r"HTTP 422\): bad sender"):
            self.send(provider="resend")
        with self.assertRaisesRegex(ValueError, "domain"):
            Mail.HttpApiDriver(provider="mailgun", api_key="k")
        with self.assertRaisesRegex(ValueError, "resend, postmark, mailgun"):
            Mail.HttpApiDriver(provider="pigeon", api_key="k")


class MailQueueTest(unittest.TestCase):
    def setUp(self) -> None:
        Queue.reset()
        self.addCleanup(Queue.reset)
        self.addCleanup(Mail.reset)
        Mail.fake()

    def test_a_queued_message_goes_out_with_the_worker(self) -> None:
        Mail.default_from = "hello@x.io"
        Mail.queue(to="Ann <ann@x.io>", subject="Welcome", html="<p>Hi</p>", headers={"X-A": "1"})
        Mail.assert_nothing_sent()
        Mail.default_from = None
        Queue.work_all()
        msg = Mail.assert_sent(to="ANN@x.io", subject="Welcome", count=1)[0]
        self.assertEqual((msg.from_addr, msg.html, msg.headers), ("hello@x.io", "<p>Hi</p>", {"X-A": "1"}))

    def test_a_wrong_address_or_header_raises_at_once(self) -> None:
        with self.assertRaises(ValueError):
            Mail.queue(to="a@x.io, b@x.io", subject="Hi", text="x")
        with self.assertRaises(ValueError):
            Mail.queue(to="a@x.io", subject="Hi\r\nBcc: b@x.io", text="x")
        with self.assertRaises(ValueError):
            Mail.deliver(to="a@x.io", subject="Hi", text="x", headers={"X-A": "1\nBcc: b@x.io"})

    def test_assertions_say_what_was_sent(self) -> None:
        Mail.deliver(to="a@x.io", subject="Hi", text="x")
        with self.assertRaisesRegex(AssertionError, r"a mail to b@x\.io, found 0 \(1 sent"):
            Mail.assert_sent(to="b@x.io")
        with self.assertRaisesRegex(AssertionError, "2 mail"):
            Mail.assert_sent(count=2)
        with self.assertRaises(AssertionError):
            Mail.assert_nothing_sent()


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
