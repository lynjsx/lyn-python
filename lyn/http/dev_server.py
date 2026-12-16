"""Zero-dependency multi-threaded HTTP development server with SSE streaming & hot reload."""

from __future__ import annotations

import json
import select
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from .app import App
from .request import PayloadTooLarge, Request
from .response import Response


class _LynHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    block_on_close = False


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
                    elif time.monotonic() - last_ping >= 15.0:
                        last_ping = time.monotonic()
                        try:
                            self.wfile.write(b": ping\n\n")
                            self.wfile.flush()
                        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                            break

            def _handle_all(self) -> None:
                limit = lyn_app.project.config.max_body_bytes
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    length = -1
                if length < 0:
                    res = Response.json({"ok": False, "error": "Invalid Content-Length"}, status=400)
                    self.close_connection = True
                elif limit is not None and length > limit:
                    # Answer without reading the body, then drop the connection (its unread bytes are garbage).
                    res = lyn_app._error_json(PayloadTooLarge(limit))
                    self.close_connection = True
                else:
                    body = self.rfile.read(length) if length > 0 else b""
                    hdrs = {k.lower(): v for k, v in self.headers.items()}
                    req = Request.build(
                        method=self.command,
                        path=self.path,
                        headers=hdrs,
                        body=body,
                        remote_ip=self.client_address[0] if self.client_address else "127.0.0.1",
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
                    for chunk in res.iter_bytes():
                        if not chunk:
                            continue
                        try:
                            self.wfile.write(chunk)
                            self.wfile.flush()
                        except (BrokenPipeError, ConnectionResetError):
                            break
                    self.close_connection = True
                else:
                    data = res.body_bytes
                    for k, v in res.header_items():
                        self.send_header(k, v)
                    if "content-length" not in res.headers:
                        self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    if self.command != "HEAD":
                        self.wfile.write(data)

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
            if cfg.studio_enabled():
                print(f"Lyn Studio UI: http://{self.host}:{actual_port}{cfg.studio_path}")
            if getattr(self.app, "_admin", None) is not None:
                print(f"Lyn Admin UI:  http://{self.host}:{actual_port}{self.app._admin.prefix}")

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
