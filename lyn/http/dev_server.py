"""Zero-dependency multi-threaded HTTP development server with SSE streaming & hot reload."""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from .app import App
from .request import PayloadTooLarge, Request
from .response import Response


class DevServer:
    def __init__(self, app: App, *, host: str = "127.0.0.1", port: int = 8080, quiet: bool = False) -> None:
        self.app = app
        self.host = host
        self.port = int(port)
        self.quiet = quiet
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        lyn_app = self.app
        quiet = self.quiet

        class LynRequestHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                if not quiet:
                    super().log_message(format, *args)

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
        ThreadingHTTPServer.allow_reuse_address = True
        self._server = ThreadingHTTPServer((self.host, self.port), self._make_handler())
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
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
