"""Zero-dependency multi-threaded HTTP development server with SSE streaming & hot reload."""

from __future__ import annotations

import io
import json
import re
import select
import socket
import sys
import threading
import time
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from .app import App
from .request import PayloadTooLarge, Request, add_header


_CTL_RE = re.compile(rb"[\x00-\x08\x0a-\x1f\x7f]")
_HEADER_LINE_RE = re.compile(rb"([!#$%&'*+.^_`|~0-9A-Za-z-]+):")
_LENGTH_RE = re.compile(rb"[0-9]{1,18}")


class _LynHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    block_on_close = False
    max_connections = 256

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._slots = threading.BoundedSemaphore(self._connection_limit())
        super().__init__(*args, **kwargs)

    def _connection_limit(self) -> int:
        """`max_connections`, or half of the files this process may open when that is less: the app needs some too."""
        try:
            import resource

            soft = resource.getrlimit(resource.RLIMIT_NOFILE)[0]
        except (ImportError, OSError, ValueError):
            return self.max_connections
        return max(1, min(self.max_connections, soft // 2)) if soft > 0 else self.max_connections

    def verify_request(self, request: Any, client_address: Any) -> bool:
        """False drops the connection: one without an address (the system may give none for a connection that was
        reset before it was accepted) comes from nobody knows where. Its request must not be carried out either."""
        return bool(client_address and client_address[0])

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._slots.acquire(blocking=False):
            # A thread for every connection a client cares to open would exhaust the machine.
            try:
                request.settimeout(1.0)
                request.sendall(b"HTTP/1.1 503 Service Unavailable\r\nRetry-After: 1\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            # No thread: one that runs gives its place back itself. (Not after an interrupt, which can come when the
            # thread already has: the second release() was an error of its own, and the server went on.)
            self._slots.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


class _DeadlineReader(io.RawIOBase):
    """Reads a socket until `deadline` (time.monotonic()), so a client that sends one byte at a time can't hold its
    thread for longer than one that sends nothing."""

    def __init__(self, sock: Any) -> None:
        self.sock = sock
        self.deadline = float("inf")

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("request took too long")
        old = self.sock.gettimeout()
        self.sock.settimeout(left if old is None else min(left, old))
        try:
            return self.sock.recv_into(buffer)
        finally:
            self.sock.settimeout(old)


class _HeaderLines:
    """Passes header lines through to http.server's parser and keeps them as received: that parser folds or skips the
    malformed ones, where a proxy in front may read them differently."""

    def __init__(self, rfile: Any, max_bytes: int) -> None:
        self.rfile = rfile
        self.left = max_bytes
        self.lines: list[bytes] = []

    def readline(self, limit: int = -1) -> bytes:
        line = self.rfile.readline(limit)
        self.left -= len(line)
        if self.left < 0:
            raise HTTPException("headers too large")
        self.lines.append(line)
        return line


def _client_disconnected(sock: Any) -> bool:
    """Non-blocking check for whether the peer closed its TCP connection."""
    try:
        readable, _, _ = select.select([sock], [], [], 0)
        if readable:
            return sock.recv(1, socket.MSG_PEEK) == b""
    except OSError:
        return True
    return False


class DevServer:
    HMR_POLL_INTERVAL = 0.15
    HMR_PING_INTERVAL = 15.0
    # Seconds: one read or write, a request's headers (with the idle wait before them), its body.
    IO_TIMEOUT = 30.0
    HEADER_TIMEOUT = 30.0
    BODY_TIMEOUT = 60.0
    MAX_HEADER_BYTES = 64 * 1024

    def __init__(self, app: App, *, host: str = "127.0.0.1", port: int = 8080, quiet: bool = False) -> None:
        self.app = app
        self.host = host
        self.port = int(port)
        self.quiet = quiet
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()

    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        lyn_app = self.app
        quiet = self.quiet
        stop_event = self._stop_event
        hmr_interval = self.HMR_POLL_INTERVAL

        class LynRequestHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            # Seconds one read or write may wait for the client.
            timeout = DevServer.IO_TIMEOUT

            def version_string(self) -> str:
                return "lyn"

            def setup(self) -> None:
                super().setup()
                self._reader = _DeadlineReader(self.connection)
                self.rfile = io.BufferedReader(self._reader)

            _refused = False  # answered before all of the request was read

            def send_error(self, *args: Any, **kwargs: Any) -> None:
                self._refused = True
                super().send_error(*args, **kwargs)

            def finish(self) -> None:
                super().finish()
                if self._refused:
                    self._read_the_rest()

            def _read_the_rest(self) -> None:
                """Closing a connection with something unread in it throws away the answer that the client hasn't read
                yet. So the rest is taken in for a second."""
                end = time.monotonic() + 1.0
                try:
                    self.connection.shutdown(socket.SHUT_WR)
                    while (left := end - time.monotonic()) > 0:
                        self.connection.settimeout(left)
                        if not self.connection.recv(65536):
                            break
                except OSError:
                    pass

            def handle_one_request(self) -> None:
                self._reader.deadline = time.monotonic() + DevServer.HEADER_TIMEOUT
                try:
                    super().handle_one_request()
                except (ConnectionError, TimeoutError):
                    self.close_connection = True

            def parse_request(self) -> bool:
                """http.server's parsing, plus what it lets through: a request whose end two servers can read
                differently (request smuggling), and control characters."""
                self.command, self.request_version = "GET", self.protocol_version  # for a refusal before they are read
                if _CTL_RE.search(self.raw_requestline.rstrip(b"\r\n")):
                    return self._refuse(400, "Bad request line")
                rfile = self.rfile
                seen = _HeaderLines(rfile, DevServer.MAX_HEADER_BYTES)
                self.rfile = seen  # type: ignore[assignment]
                try:
                    if not super().parse_request():
                        return False
                finally:
                    self.rfile = rfile
                counts: dict[bytes, int] = {}
                for line in seen.lines:
                    text = line[:-2] if line.endswith(b"\r\n") else line.rstrip(b"\n")
                    if not text:
                        continue
                    m = _HEADER_LINE_RE.match(text)
                    if m is None or _CTL_RE.search(text):
                        return self._refuse(400, "Bad header")
                    name = m.group(1).lower()
                    counts[name] = counts.get(name, 0) + 1
                    if name == b"content-length" and not _LENGTH_RE.fullmatch(text[m.end() :].strip(b" \t")):
                        return self._refuse(400, "Invalid Content-Length")
                if counts.get(b"host", 0) > 1 or counts.get(b"content-length", 0) > 1:
                    return self._refuse(400, "Repeated header")
                if counts.get(b"transfer-encoding"):
                    if counts.get(b"content-length"):
                        return self._refuse(400, "Content-Length with Transfer-Encoding")
                    return self._refuse(501, "Transfer-Encoding is not supported: send a Content-Length")
                return True

            def _refuse(self, status: int, message: str) -> bool:
                """Answers and closes: what follows on the connection can't be told from a new request."""
                self.close_connection = self._refused = True
                self.requestline = self.raw_requestline.decode("latin-1").rstrip("\r\n")
                self.command = self.command or "GET"  # (None again once http.server began to read the line)
                if self.request_version == "HTTP/0.9":
                    self.request_version = self.protocol_version
                data = json.dumps({"ok": False, "error": message}).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Connection", "close")
                self.end_headers()
                self._write(data)
                return False

            def _write(self, data: bytes) -> None:
                # In pieces: the socket timeout covers one whole sendall().
                for i in range(0, len(data), 65536):
                    self.wfile.write(data[i : i + 65536])

            def _read_body(self, length: int) -> bytes:
                # A minute, and more for a big body: at least 16 KB a second.
                self._reader.deadline = time.monotonic() + DevServer.BODY_TIMEOUT + length / 16384
                body = self.rfile.read(length) if length > 0 else b""
                if len(body) < length:
                    raise ConnectionError("request body cut short")
                return body

            def log_message(self, format: str, *args: Any) -> None:
                if not quiet:
                    super().log_message(format, *args)

            def _stream_hmr_sse(self) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Accel-Buffering", "no")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True

                last = lyn_app.project.hmr_fingerprint()
                payload = json.dumps(last, separators=(",", ":"))
                try:
                    self.wfile.write(f"data: {payload}\n\n".encode("utf-8"))
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    return

                last_ping = time.monotonic()
                while not stop_event.wait(hmr_interval):
                    if _client_disconnected(self.connection):
                        break
                    if not lyn_app.project.config.hmr_enabled():
                        break
                    now = lyn_app.project.hmr_fingerprint()
                    if now["code"] != last["code"] or now["css"] != last["css"]:
                        last = now
                        payload = json.dumps(now, separators=(",", ":"))
                        try:
                            self.wfile.write(f"data: {payload}\n\n".encode("utf-8"))
                            self.wfile.flush()
                            last_ping = time.monotonic()
                        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                            break
                    elif time.monotonic() - last_ping >= DevServer.HMR_PING_INTERVAL:
                        last_ping = time.monotonic()
                        try:
                            self.wfile.write(b": ping\n\n")
                            self.wfile.flush()
                        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                            break

            def _handle_all(self) -> None:
                limit = lyn_app.project.config.max_body_bytes
                length = int(self.headers.get("Content-Length") or 0)
                if limit is not None and length > limit:
                    # Answer without reading the body, then drop the connection (its unread bytes are garbage).
                    res = lyn_app._error_json(PayloadTooLarge(limit))
                    self.close_connection = self._refused = True
                else:
                    body = self._read_body(length)
                    hdrs: dict[str, str] = {}
                    for k, v in self.headers.items():
                        add_header(hdrs, k, v)
                    req = Request.build(
                        method=self.command,
                        path=self.path,
                        headers=hdrs,
                        body=body,
                        remote_ip=self.client_address[0],
                    )
                    if (
                        req.method == "GET"
                        and req.path == "/_lyn/hmr"
                        and "text/event-stream" in req.header("accept").lower()
                        and lyn_app.project.config.hmr_enabled()
                        and lyn_app._studio.allows(req)
                    ):
                        self._stream_hmr_sse()
                        return
                    res = lyn_app.handle(req)

                self.send_response(res.status)
                if res.is_stream:
                    for k, v in res.header_items():
                        self.send_header(k, v)
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.close_connection = True
                    chunks = res.iter_bytes()
                    try:
                        for chunk in chunks:
                            if chunk:
                                self._write(chunk)
                            elif _client_disconnected(self.connection):
                                break
                    except OSError:
                        pass
                    finally:
                        chunks.close()
                else:
                    data = res.body_bytes
                    for k, v in res.header_items():
                        self.send_header(k, v)
                    if "content-length" not in res.headers:
                        self.send_header("Content-Length", str(len(data)))
                    if self.close_connection:
                        self.send_header("Connection", "close")
                    self.end_headers()
                    if self.command != "HEAD":
                        self._write(data)

            do_GET = _handle_all
            do_POST = _handle_all
            do_PUT = _handle_all
            do_PATCH = _handle_all
            do_DELETE = _handle_all
            do_HEAD = _handle_all
            do_OPTIONS = _handle_all

        return LynRequestHandler

    def start(self, background: bool = False) -> ThreadingHTTPServer:
        self._stop_event.clear()
        self._server = _LynHTTPServer((self.host, self.port), self._make_handler())
        actual_port = self._server.server_address[1]
        self.port = actual_port

        if not self.quiet:
            cfg = self.app.project.config
            print(f"lyn-python dev server listening on http://{self.host}:{actual_port}")
            # They are for this computer, at a name of it, also when the server listens on every address
            here = f"http://{'localhost' if self.host in ('', '0.0.0.0', '::') else self.host}:{actual_port}"
            if cfg.studio_enabled():
                print(f"Lyn Studio UI: {here}{cfg.studio_path}")
            if getattr(self.app, "_admin", None) is not None:
                print(f"Lyn Admin UI:  {here}{self.app._admin.prefix}")
            sys.stdout.flush()  # (a file, or a container's log)

        if background:
            self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
            self._thread.start()
            return self._server

        try:
            self._server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            self.stop()
        return self._server

    def stop(self) -> None:
        self._stop_event.set()
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
            self._thread = None
