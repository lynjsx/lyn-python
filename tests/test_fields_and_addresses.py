"""Form fields the server fills in, and the addresses of redirects as each server sends them."""

from __future__ import annotations

import asyncio
import http.client
import io
import socket
import unittest
from typing import Any

from devtools_base import DevtoolsCase, call
from lyn._net import remote_header
from lyn.http.dev_server import DevServer
from lyn.http.response import Response, is_external_url, safe_location
from lyn.runtime.raw_html import RawHtml


def select(value: Any, options: str) -> str:
    return RawHtml.select_options(value, RawHtml(options))


class FieldsTest(unittest.TestCase):
    def test_a_textarea(self) -> None:
        for value, text in ((True, "1"), (False, ""), (None, ""), (0, "0"), (2.5, "2.5"), ("\nx", "\nx"), ("\r\nx", "\r\nx"), ("</textarea><b>", "&lt;/textarea&gt;&lt;b&gt;"), (RawHtml("<b>"), "&lt;b&gt;"), (["a"], "[&#39;a&#39;]")):
            self.assertEqual(RawHtml.textarea_value(value), "\n" + text)  # (browsers drop the first line break)

    def test_the_option_of_the_value(self) -> None:
        ab = '<option value="a">A</option><option value="b">B</option>'
        for value, options, marked in (
            ("b", ab, '<option value="a">A</option><option value="b" selected>B</option>'), ("z", ab, ab), (None, ab, ab), ("", ab, ab),
            ("a", '<option value="a">1</option><option value="a">2</option>', '<option value="a" selected>1</option><option value="a">2</option>'),
            (["a", "b", "z"], ab, '<option value="a" selected>A</option><option value="b" selected>B</option>'), ([], ab, ab), (("b",), ab, '<option value="a">A</option><option value="b" selected>B</option>'),
            ("b", '<option value="a" selected class="x">A</option><option value="b">B</option>', '<option value="a" class="x">A</option><option value="b" selected>B</option>'),
            (2, '<option value="2">x</option>', '<option value="2" selected>x</option>'), (True, '<option value="1">x</option>', '<option value="1" selected>x</option>'),
            (None, '<option value="">Choose</option>', '<option value="" selected>Choose</option>'), (False, "<option value>x</option>", "<option value selected>x</option>"),
            ('<"&', '<option value="&lt;&quot;&amp;">x</option>', '<option value="&lt;&quot;&amp;" selected>x</option>'),
            ("two words", "<option>\n two <!--pe:t:1-->\n words<!--/pe:t:1--></option>", "<option selected>\n two <!--pe:t:1-->\n words<!--/pe:t:1--></option>"),
            ("x", '<option title="a > b selected" value="x">1</option>', '<option title="a > b selected" value="x" selected>1</option>'),
            ("x", "<option title='selected' value='x'>1<option value=y>2", "<option title='selected' value='x' selected>1<option value=y>2"),
            ("y", "<option value=x>1<option value=y>2</select>", "<option value=x>1<option value=y selected>2</select>"),
            ("a", '<optgroup label="a"><option value="b">b</optgroup><OPTION value="a">a</OPTION>', '<optgroup label="a"><option value="b">b</optgroup><OPTION value="a" selected>a</OPTION>'),
            ("a", "<p>none</p><options>a</options>", "<p>none</p><options>a</options>"), ("a", "", ""), ("a", '<option value="a', '<option value="a'),
        ):  # fmt: skip
            with self.subTest(value, options=options):
                self.assertEqual(select(value, options), marked)

    def test_long_ones_take_no_time(self) -> None:
        many = "".join(f'<option value="{i}">{i}</option>' for i in range(20_000))
        self.assertEqual(select(19_999, many).count(" selected"), 1)
        for text in ('<option "' * 3000, "<option " + " a" * 50_000, "<option>" + "<!--" * 20_000, "<option>" + " " * 100_000):
            select("x", text)


class AddressTest(DevtoolsCase):
    def test_how_a_header_holds_it(self) -> None:
        for given, sent in (
            ("/café?q=a b", "/caf%C3%A9?q=a%20b"), ("/a%20b%C3%A9?x=%zz", "/a%20b%C3%A9?x=%zz"), ("/日本/\U0001f600", "/%E6%97%A5%E6%9C%AC/%F0%9F%98%80"), ("/\udcff\ud800", "/%EF%BF%BD%EF%BF%BD"),
            ("/a;b=c&d=[e]|\"<>{}^`'()*!~$,#x", "/a;b=c&d=[e]|\"<>{}^`'()*!~$,#x"), ("", ""), ("next", "next"), (5, "5"),
        ):  # fmt: skip
            self.assertEqual(safe_location(given), sent)
            self.assertEqual(Response(headers={"Location": str(given)}).header_items(), [("location", sent)])
        with self.assertRaises(ValueError):
            Response(headers={"location": "/a\r\nset-cookie: x=1"}).header_items()

    def test_a_character_no_header_can_hold(self) -> None:
        for value in ("a\u010ab", "\u012f/other.example", "日本", "\ud800"):
            with self.subTest(value), self.assertRaisesRegex(ValueError, "'x-title' holds"):
                Response(headers={"X-Title": value}).header_items()
        self.assertEqual(Response(headers={"X-Title": "Caf\xe9"}).header_items(), [("x-title", "Caf\xe9")])
        app = self.app(files={"ui/api/t.lynpy": "from lyn import Response\n\n\n@route('/t')\ndef t():\n    return Response('x', headers={'x-title': 'a\u010ab'})\n"})
        self.assertIn("percent-encode it", call(app, "GET", "/t").body_string)

    def test_an_address_from_the_visitor_over_a_connection(self) -> None:
        """One Location line, on this site, and nothing after it: for a page, an endpoint, sign-in's next and OAuth's."""
        files = {
            "ui/pages/onward.lynpy": "def Onward(next: Query[str] = '/'):\n    Page.redirect(next)\n    return <p>x</p>\n",
            "ui/api/go.lynpy": (
                "from lyn import Auth, Response\n\n\n@route('/go')\ndef go(next: Query[str] = '/'):\n    return Response.redirect(next)\n\n"
                "@route('/in')\ndef signin(next: Query[str] = '/'):\n    Auth.login({'id': 1})\n    return Response.redirect(next)\n"
            ),
        }
        server = DevServer(self.app(files=files), host="127.0.0.1", port=0, quiet=True)
        port = server.start(background=True).server_address[1]
        self.addCleanup(server.stop)
        for path in ("/onward", "/go", "/in"):
            for sent in ("/%C4%AF/other.example", "%C4%8D%C4%8A", "/%C4%8D%C4%8AX-Added:%201"):
                with self.subTest(path + sent), socket.create_connection(("127.0.0.1", port), timeout=10) as conn:
                    conn.sendall(f"GET {path}?next={sent} HTTP/1.0\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode())
                    head = conn.makefile("rb").read().split(b"\r\n\r\n")[0].split(b"\r\n")
                    self.assertIn(b" 302 ", head[0])
                    self.assertEqual([line for line in head if line.lower().startswith(b"location")], [b"location: " + sent.encode()])
                    self.assertFalse([line for line in head if line.startswith((b"X-Added", b"/"))])

    def test_what_may_be_another_site(self) -> None:
        for address in (" /next", " next", "/a\tb", "/a\x7f", "/a\x85b", "/a\nb", "\0/a"):
            with self.subTest(address):
                self.assertTrue(is_external_url(address))
                with self.assertRaises(ValueError):
                    Response.redirect(address)
        self.assertFalse(is_external_url("/a b"))
        for address in ("https://a.example/\tb", "/\r\nx", "\x01https://a.example"):
            with self.assertRaisesRegex(ValueError, "control character"):
                Response.redirect(address, allow_external=True)
        self.assertEqual(Response.redirect(" https://a.example/é", allow_external=True).headers["location"], "%20https://a.example/%C3%A9")

    def test_a_redirect_on_every_server(self) -> None:
        files = {
            "ui/api/go.lynpy": "from lyn import Response, route\n\n\n@route('/go')\ndef go():\n    return Response.redirect('/café/日本')\n\n\n@route('/own')\ndef own():\n    return Response('', status=302, headers={'location': '/né'})\n",
            "ui/pages/old.lynpy": "from lyn import Page\n\n\ndef Old():\n    Page.redirect('/über uns')\n    return <p>x</p>\n",
        }
        app = self.app(files=files)
        wanted = {"/go": "/caf%C3%A9/%E6%97%A5%E6%9C%AC", "/own": "/n%C3%A9", "/old": "/%C3%BCber%20uns"}
        for path, location in wanted.items():
            sent: list[Any] = []
            environ = {"REQUEST_METHOD": "GET", "PATH_INFO": path, "QUERY_STRING": "", "SERVER_NAME": "localhost", "SERVER_PORT": "80", "REMOTE_ADDR": "127.0.0.1", "wsgi.input": io.BytesIO(), "CONTENT_LENGTH": "0"}
            b"".join(app(environ, lambda status, headers, *_: sent.append((status[:3], dict(headers)["location"]))))
            self.assertEqual(sent, [("302", location)])

            async def receive() -> dict[str, Any]:
                return {"type": "http.request", "body": b"", "more_body": False}

            messages: list[dict[str, Any]] = []

            async def send(message: dict[str, Any]) -> None:
                messages.append(message)

            scope = {"type": "http", "method": "GET", "path": path, "query_string": b"", "headers": [(b"host", b"localhost")], "client": ("127.0.0.1", 5), "scheme": "http"}
            asyncio.run(app.asgi(scope, receive, send))
            self.assertEqual(dict(messages[0]["headers"])[b"location"], location.encode())
        server = DevServer(app, host="127.0.0.1", port=0, quiet=True)
        port = server.start(background=True).server_address[1]
        self.addCleanup(server.stop)
        for path, location in wanted.items():
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            conn.request("GET", path)
            res = conn.getresponse()
            self.assertEqual((res.status, res.getheader("location")), (302, location))
            conn.close()

    def test_a_page_that_goes_on_to_where_a_link_says(self) -> None:
        app = self.app(files={"ui/pages/next.lynpy": "from lyn import Page\n\n\ndef Next(to: Query[str] = '/'):\n    Page.redirect(to)\n    return <p>x</p>\n"})
        for to, status in (("%2Fhome", 302), ("%20%2F%2Fevil.example", 500), ("%2F%09%2Fevil.example", 500), ("%20%2Fhome", 500), ("%2Fa%0D%0Ab", 500)):
            res = call(app, "GET", f"/next?to={to}")
            self.assertEqual((res.status, "location" in res.headers), (status, status == 302), to)


class ProxyHeadersTest(unittest.TestCase):
    """Never less strict than the released rule: a name only this version knows can refuse, and lets nobody in."""

    def test_an_address_of_an_unknown_name(self) -> None:
        for name in ("X-Acme-Client-IP", "X-Acme-Real-IP", "Client-IP", "Envoy-Connecting-IP"):
            with self.subTest(name):
                self.assertIsNone(remote_header({name: "127.0.0.1"}))
                self.assertIsNotNone(remote_header({name: "203.0.113.9"}))
                self.assertIsNotNone(remote_header({name: "127.0.0.1", "X-Forwarded-Proto": "https"}))  # by a proxy, for whom isn't said
                self.assertIsNotNone(remote_header({name: "127.0.0.1", "Via": "1.1 proxy"}))
        for name in ("X-Forwarded-For", "X-Original-Forwarded-For", "X-Real-IP", "My-CF-Connecting-IP"):
            self.assertIsNone(remote_header({name: "127.0.0.1", "X-Forwarded-Proto": "https"}))
        self.assertIsNone(remote_header({"Forwarded": "for=127.0.0.1;proto=https"}))
        self.assertIsNotNone(remote_header({"Forwarded": "proto=https", "X-Acme-Client-IP": "127.0.0.1"}))


if __name__ == "__main__":
    unittest.main()
