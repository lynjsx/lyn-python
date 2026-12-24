"""The development server's own behaviour at the socket: malformed, slow and cut-off requests, its limit of connections,
and the stream hot reloading listens to."""

from __future__ import annotations

import contextlib
import json
import os
import re
import socket
import struct
import sys
import threading
import time
import unittest
from socketserver import ThreadingMixIn
from typing import Any, Iterator
from unittest.mock import patch

from devtools_base import DevtoolsCase
from lyn import App, DevServer
from lyn.http import dev_server
from lyn.http.dev_server import _client_disconnected, _LynHTTPServer
from lyn.http.response import Response

STREAM = b"GET /_lyn/hmr HTTP/1.1\r\nHost: localhost\r\nAccept: text/event-stream\r\n\r\n"
PAGE = b"GET / HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n"


class DevServerTest(DevtoolsCase):
    def serve(self, app: App | None = None) -> DevServer:
        srv = DevServer(app or self.app(), port=0, quiet=True)
        srv.start(background=True)
        self.addCleanup(srv.stop)
        # What http.server prints as a traceback: none of these requests may cause one
        crashes: list[Any] = []
        crash = patch.object(_LynHTTPServer, "handle_error", lambda *a: crashes.append(sys.exc_info()[1]))
        crash.start()
        self.addCleanup(crash.stop)
        self.addCleanup(lambda: self.assertEqual(crashes, []))
        return srv

    def connect(self, srv: DevServer) -> socket.socket:
        sock = socket.create_connection(("127.0.0.1", srv.port), timeout=10)
        self.addCleanup(sock.close)
        return sock

    def raw(self, srv: DevServer, sent: bytes, *, end: bool = False) -> bytes:
        sock = self.connect(srv)
        sock.sendall(sent)
        if end:
            sock.shutdown(socket.SHUT_WR)
        return self.rest(sock)

    @staticmethod
    def rest(sock: socket.socket) -> bytes:
        out = b""
        with contextlib.suppress(ConnectionError):
            while piece := sock.recv(65536):
                out += piece
        return out

    @staticmethod
    def until(sock: socket.socket, wanted: str) -> bytes:
        """What came, up to a match of the pattern `wanted`."""
        out = b""
        while not re.search(wanted.encode(), out):
            piece = sock.recv(65536)
            if not piece:
                raise AssertionError(f"the connection ended without {wanted!r}: {out!r}")
            out += piece
        return out

    def event(self, sock: socket.socket) -> Any:
        m = re.search(rb"data: (.*)\n\n", self.until(sock, "data: .*\n\n"))
        return json.loads(m.group(1)) if m else None

    def test_malformed_requests_are_answered(self) -> None:
        srv = self.serve()
        for sent, status in (
            (b"GET /\x01 HTTP/1.1\r\nHost: localhost\r\n\r\n", b"400"),
            (b"\x00\x01\r\n\r\n", b"400"),
            (b"GET / HTTP/1.1\r\nHost: localhost\r\nX: a\x00b\r\n\r\n", b"400"),
            (b"GET / HTTP/1.1\r\nHost: a\r\nHost: b\r\n\r\n", b"400"),
            (b"GET / HTTP/1.1\r\nHost: localhost\r\nContent-Length: +5\r\n\r\nhello", b"400"),
            (b"GET / HTTP/1.1\r\nHost: localhost\r\nX: " + b"a" * 70_000 + b"\r\n\r\n", b"431"),
            (b"GET /" + b"a" * 70_000 + b" HTTP/1.1\r\n\r\n", b"414"),
            (b"BREW / HTTP/1.1\r\nHost: localhost\r\n\r\n", b"501"),
        ):
            with self.subTest(sent[:40]):
                self.assertEqual(self.raw(srv, sent).split(b" ", 2)[1], status)
        # HTTP/0.9 has neither headers nor a status line
        self.assertIn(b"<p>hi</p>", self.raw(srv, b"GET /\r\n\r\n"))
        self.assertIn(b"200 OK", self.raw(srv, PAGE))

    def test_how_long_a_refused_client_is_listened_to(self) -> None:
        """Until it has the answer and closes, and at most for a second."""
        srv = self.serve()
        ended = threading.Event()
        end = _LynHTTPServer.shutdown_request

        def shutdown_request(server: Any, request: Any) -> None:
            ended.set()
            end(server, request)

        with patch.object(_LynHTTPServer, "shutdown_request", shutdown_request):
            for sent, closes, least, most in ((b"BREW / HTTP/1.1\r\n\r\n", False, 0.8, 5), (b"BREW / HTTP/1.1\r\n\r\n", True, 0, 0.7), (PAGE, False, 0, 0.7)):
                with self.subTest(sent, closes=closes):
                    ended.clear()
                    began = time.monotonic()
                    sock = self.connect(srv)
                    sock.sendall(sent)
                    self.assertIn(b"HTTP/1.1 ", self.rest(sock))
                    self.assertLess(time.monotonic() - began, 0.7, "the client knows at once that this was all")
                    if closes:
                        sock.close()
                    self.assertTrue(ended.wait(5))
                    self.assertTrue(least <= time.monotonic() - began <= most, time.monotonic() - began)

    def test_a_request_that_stops_half_way_gets_no_answer(self) -> None:
        srv = self.serve()
        cut = b"POST / HTTP/1.1\r\nHost: localhost\r\nContent-Length: 10\r\n\r\nabc"
        self.assertEqual(self.raw(srv, cut, end=True), b"")
        with patch.object(DevServer, "HEADER_TIMEOUT", 0.4):
            sock = self.connect(srv)
            began = time.monotonic()
            with contextlib.suppress(ConnectionError):  # one byte at a time never waits as long as a read may
                for byte in PAGE[:-2] * 3:
                    sock.sendall(bytes([byte]))
                    time.sleep(0.02)
            self.assertLess(time.monotonic() - began, 3)
            self.assertEqual(self.rest(sock), b"")
        self.assertIn(b"200 OK", self.raw(srv, PAGE))

    def test_no_more_connections_than_it_has_room_for(self) -> None:
        with patch.object(_LynHTTPServer, "max_connections", 1):
            srv = self.serve()
        held = self.connect(srv)
        held.sendall(STREAM)
        self.until(held, "data: ")
        self.assertIn(b"503 Service Unavailable", self.raw(srv, PAGE).split(b"\r\n", 1)[0])
        held.close()  # the stream notices, and its place is free again
        for _ in range(100):
            if b"200 OK" in self.raw(srv, PAGE):
                break
            time.sleep(0.05)
        else:
            self.fail("the closed connection still holds its place")

    def test_a_connection_it_could_not_start_gives_its_place_back(self) -> None:
        srv = self.serve()
        server = srv._server
        assert isinstance(server, _LynHTTPServer)
        free = server._slots._value  # type: ignore[attr-defined]
        with patch.object(threading.Thread, "start", side_effect=RuntimeError("can't start new thread")), self.assertRaises(RuntimeError):
            server.process_request(None, ("127.0.0.1", 1))
        self.assertEqual(server._slots._value, free)  # type: ignore[attr-defined]

        class Gone:
            closed = False

            def settimeout(self, seconds: float) -> None:
                pass

            def sendall(self, sent: bytes) -> None:
                raise BrokenPipeError

            def shutdown(self, how: int) -> None:
                raise OSError

            def close(self) -> None:
                self.closed = True

        client = Gone()
        with patch.object(server, "_slots", threading.BoundedSemaphore(1)) as slots:
            slots.acquire()
            server.process_request(client, ("127.0.0.1", 1))  # refused, and gone before it could be told
        self.assertTrue(client.closed)

    def test_an_interrupt_ends_the_server_whenever_it_comes(self) -> None:
        """Ctrl+C, or a SIGTERM, just when a connection's thread has started and given its place back already."""
        server = self.serve()._server
        assert isinstance(server, _LynHTTPServer)

        def interrupted(*_args: Any) -> None:
            server._slots.release()
            raise KeyboardInterrupt

        with patch.object(ThreadingMixIn, "process_request", side_effect=interrupted), self.assertRaises(KeyboardInterrupt):
            server.process_request(None, ("127.0.0.1", 1))

    def test_its_limit_follows_the_number_of_files_it_may_open(self) -> None:
        server = self.serve()._server
        assert isinstance(server, _LynHTTPServer)
        with patch.dict(sys.modules, {"resource": None}):  # Windows
            self.assertEqual(server._connection_limit(), 256)
        try:
            import resource
        except ImportError:
            self.skipTest("this system has no limits of that kind")
        for soft, limit in ((100, 50), (1, 1), (1 << 20, 256), (-1, 256)):
            with patch.object(resource, "getrlimit", return_value=(soft, soft)):
                self.assertEqual(server._connection_limit(), limit)

    def test_hot_reloading_hears_of_a_change_and_ends_when_it_is_turned_off(self) -> None:
        app = self.app()
        srv = self.serve(app)
        with patch.object(DevServer, "HMR_PING_INTERVAL", 0.2):
            sock = self.connect(srv)
            sock.sendall(STREAM)
            first = self.event(sock)
            self.until(sock, ": ping\n\n")  # nothing changed: a comment keeps proxies from closing it
            path = self.write("ui/pages/index.lynpy", "def Index():\n    return <p>changed</p>\n")
            os.utime(path, (time.time() + 5, time.time() + 5))
            self.assertNotEqual(self.event(sock)["code"], first["code"])
            app.project.config.hot_reload = False
            self.assertNotIn(b"data:", self.rest(sock))

    def test_a_stream_whose_reader_went_away_is_closed(self) -> None:
        closed = threading.Event()

        def beats() -> Iterator[bytes]:
            try:
                yield b"first"
                while True:  # an empty piece: "is the reader still there?"
                    yield b""
                    time.sleep(0.01)
            finally:
                closed.set()

        def flood() -> Iterator[bytes]:
            try:
                while True:
                    yield b"x" * 65536
            finally:
                closed.set()

        app = self.app()
        srv = self.serve(app)
        for pieces in (beats, flood):
            with self.subTest(pieces.__name__):
                closed.clear()
                with patch.object(app, "handle", lambda req, p=pieces: Response.stream(p())):
                    sock = self.connect(srv)
                    sock.sendall(PAGE)
                    self.until(sock, "\r\n\r\n")
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                    sock.close()
                    self.assertTrue(closed.wait(10))

    def test_whether_a_client_is_still_there(self) -> None:
        here, there = socket.socketpair()
        self.addCleanup(here.close)
        self.addCleanup(there.close)
        self.assertFalse(_client_disconnected(here))
        there.sendall(b"more")
        self.assertFalse(_client_disconnected(here))
        here.recv(4)
        there.close()
        self.assertTrue(_client_disconnected(here))
        with patch.object(dev_server.select, "select", side_effect=OSError(9, "Bad file descriptor")):
            self.assertTrue(_client_disconnected(here))


if __name__ == "__main__":
    unittest.main()
