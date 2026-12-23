"""What mail servers and mail services are sent, and what they answer: a goodbye that fails, a recipient they refuse."""

from __future__ import annotations

import json
import logging
import socketserver
import threading
import unittest
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qsl

from devtools_base import DevtoolsCase, Studio, data
from lyn import Mail, Queue, activity_store
from lyn.activity_store import ActivityStore


class MailServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = daemon_threads = True

    def __init__(self, goodbye: str = "221 Bye", refuse: tuple[str, ...] = ()) -> None:
        self.goodbye, self.refuse = goodbye, refuse
        self.taken: list[tuple[list[str], str]] = []
        super().__init__(("127.0.0.1", 0), Session)

    def handle_error(self, request: Any, client_address: Any) -> None:
        raise AssertionError("the mail server of the test failed")


class Session(socketserver.StreamRequestHandler):
    server: MailServer

    def say(self, line: str) -> None:
        self.wfile.write(line.encode() + b"\r\n")

    def handle(self) -> None:
        self.say("220 test")
        to: list[str] = []
        while line := self.rfile.readline().decode().strip():
            verb = line.split(":")[0].split(" ")[0].upper()
            if verb == "RCPT":
                address = line.partition("<")[2].partition(">")[0]
                if address in self.server.refuse:
                    self.say("550 5.1.1 No such user here")
                    continue
                to.append(address)
            elif verb == "DATA":
                self.say("354 Go on")
                body = b""
                while not body.endswith(b"\r\n.\r\n"):
                    body += self.rfile.readline()
                self.server.taken.append((to, body.decode()))
                to = []
            elif verb == "QUIT":
                if self.server.goodbye:
                    self.say(self.server.goodbye)
                return
            self.say("250 Fine")


class MailCase(DevtoolsCase):
    def setUp(self) -> None:
        super().setUp()
        self.addCleanup(Mail.reset)

    def mail_server(self, **answers: Any) -> MailServer:
        server = MailServer(**answers)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        Mail.use(Mail.SmtpDriver(host="127.0.0.1", port=server.server_address[1]))
        return server


class MailServerTest(MailCase):
    def test_a_goodbye_that_fails_sends_nothing_twice(self) -> None:
        for goodbye in ("421 4.3.2 Shutting down", "500 What?", "", "no answer of a mail server"):
            with self.subTest(goodbye):
                server = self.mail_server(goodbye=goodbye)
                Mail.deliver(to="ann@x.io", subject="Direct", text="Hi")
                Mail.queue(to="ann@x.io", subject="Queued", text="Hi")
                Queue.work_all()
                self.assertEqual([to for to, _ in server.taken], [["ann@x.io"]] * 2)
                self.assertEqual((Queue.stats()["failed"], Queue.stats()["queued"]), (0, 0))

    def test_an_error_before_that_counts(self) -> None:
        server = self.mail_server(refuse=("ann@x.io",), goodbye="421 Bye")
        with self.assertRaisesRegex(Exception, "No such user here"):
            Mail.deliver(to="ann@x.io", subject="x", text="Hi")
        self.assertEqual(server.taken, [])

    def test_the_recipients_it_refuses(self) -> None:
        """The others have the mail, so it isn't sent again: the log and Studio say who didn't get it."""
        server = self.mail_server(refuse=("bob@x.io",))
        st = Studio(self.app())
        with patch.object(activity_store, "in_tests", lambda: False):
            ActivityStore.keep_in(st.app.project.config.cache_path)
        st.ask("GET", "overview")
        logging.getLogger("lyn.mail").setLevel(logging.WARNING)
        with self.assertLogs("lyn.mail", "WARNING") as seen:
            msg = Mail.deliver(to=["ann@x.io", "bob@x.io"], subject="Both", text="Hi", headers={"Cc": "cy@x.io", "Bcc": "di@x.io"})
        self.assertEqual(msg.refused, {"bob@x.io": "550 5.1.1 No such user here"})
        self.assertEqual([sorted(to) for to, _ in server.taken], [["ann@x.io", "cy@x.io", "di@x.io"]])
        self.assertNotIn("di@x.io", server.taken[0][1])
        self.assertIn("refused bob@x.io (550 5.1.1 No such user here)", seen.output[0])
        mail = data(st.ask("GET", "mail"))["messages"][0]
        self.assertEqual((mail["status"], mail["error"]), ("sent", "refused bob@x.io (550 5.1.1 No such user here)"))
        self.assertIsNone(Mail.deliver(to="ann@x.io", subject="One", text="Hi").refused)


class ServiceTest(MailCase):
    HEADERS = {"BCC": '"Doe, Ann" <ann@x.io>, bob@x.io', "Cc": "cy@x.io", "reply-to": "Desk <desk@x.io>", "X-Tag": "a, b", "To": "di@x.io"}

    def sent(self, provider: str, headers: dict[str, str]) -> Any:
        Mail.use(Mail.ArrayDriver())
        msg = Mail.deliver(to="eve@x.io", from_addr="me@x.io", subject="Hi", text="Hello", headers=headers)
        return Mail.HttpApiDriver(provider=provider, api_key="k", domain="d").request_for(msg)[1]

    def test_recipients_among_the_headers(self) -> None:
        self.assertEqual(json.loads(self.sent("resend", self.HEADERS)), {
            "from": "me@x.io", "to": ["eve@x.io", "di@x.io"], "cc": ["cy@x.io"], "bcc": ['"Doe, Ann" <ann@x.io>', "bob@x.io"], "reply_to": ["Desk <desk@x.io>"],
            "subject": "Hi", "text": "Hello", "headers": {"X-Tag": "a, b"},
        })  # fmt: skip
        self.assertEqual(json.loads(self.sent("postmark", self.HEADERS)), {
            "From": "me@x.io", "To": "eve@x.io, di@x.io", "Cc": "cy@x.io", "Bcc": '"Doe, Ann" <ann@x.io>, bob@x.io', "ReplyTo": "Desk <desk@x.io>", "Subject": "Hi", "TextBody": "Hello",
            "Headers": [{"Name": "X-Tag", "Value": "a, b"}],
        })  # fmt: skip
        self.assertEqual(parse_qsl(self.sent("mailgun", self.HEADERS)), [
            ("from", "me@x.io"), ("to", "eve@x.io"), ("to", "di@x.io"), ("cc", "cy@x.io"), ("bcc", '"Doe, Ann" <ann@x.io>'), ("bcc", "bob@x.io"), ("subject", "Hi"), ("text", "Hello"),
            ("h:Reply-To", "Desk <desk@x.io>"), ("h:X-Tag", "a, b"),
        ])  # fmt: skip
        self.assertEqual(json.loads(self.sent("resend", {"Bcc": ""})), {"from": "me@x.io", "to": "eve@x.io".split(), "subject": "Hi", "text": "Hello"})

    def test_what_is_no_address(self) -> None:
        for value in ("not an address", "a@x.io b@x.io", "a@x.io; b@x.io"):
            for provider in ("resend", "postmark", "mailgun"):
                with self.subTest(value, provider=provider), self.assertRaises(ValueError):
                    self.sent(provider, {"Bcc": value})
        with self.assertRaises(ValueError):
            Mail.queue(to="a@x.io", subject="x", text="x", headers={"To": "b@x.io c@x.io"})
        for to in ("a@x.io", ["a@x.io"]):
            made = Mail._message(to=to, subject="x", html=None, text="x", from_addr=None, headers={"To": "b@x.io, ,c@x.io"})
            self.assertEqual(made.to, ["a@x.io", "b@x.io", "c@x.io"])
        for name, argument in (("From", "from_addr="), ("SUBJECT", "subject=")):
            with self.assertRaisesRegex(ValueError, f"pass {argument}"):
                Mail.deliver(to="a@x.io", subject="x", text="x", headers={name: "b@x.io"})

    def test_a_to_header_with_a_mail_server(self) -> None:
        server = self.mail_server()
        Mail.deliver(to="ann@x.io", subject="x", text="x", headers={"To": "bob@x.io"})
        self.assertEqual(server.taken[0][0], ["ann@x.io", "bob@x.io"])



class NameTest(MailCase):
    def test_a_name_with_an_address_in_it_adds_nobody(self) -> None:
        server = self.mail_server()
        for to, reached in (
            ('"Jo <other@y.test>" <me@x.test>', ["me@x.test"]),
            ('"Ann \\"B\\", <other@y.test>" <me@x.test>', ["me@x.test"]),
            (["me@x.test", '"Doe, Ann" <ann@x.test>'], ["me@x.test", "ann@x.test"]),
        ):
            Mail.deliver(to=to, from_addr="shop@x.test", subject="Hi", text="Hello")
            self.assertEqual(server.taken.pop()[0], reached)
        with self.assertRaises(ValueError):
            Mail.deliver(to="Jo <other@y.test> <me@x.test>", from_addr="shop@x.test", subject="Hi", text="Hello")
        self.assertEqual(server.taken, [])


if __name__ == "__main__":
    unittest.main()
