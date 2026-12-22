"""Built-in Language Server Protocol (LSP 3.17) server over stdio (`lynpy lsp`)
providing live .lynpy diagnostics, document symbols, completions, and hover
for VS Code, Neovim, Zed, Helix, and PyCharm.
"""

from __future__ import annotations

import json
import re
import sys
import warnings
from typing import Any, BinaryIO

from ..compiler.analyzer import Analyzer
from ..compiler.file_compiler import FileCompiler
from ..errors import CompileError
from ..version import VERSION
from .pycheck import host_diagnostics

COMPLETIONS: list[dict[str, Any]] = [
    {"label": "state", "kind": 3, "detail": "state(initial)", "documentation": "Declare reactive island state variable"},
    {"label": "context", "kind": 3, "detail": 'context("key", default)', "documentation": "Share reactive state across islands"},
    {"label": "live", "kind": 3, "detail": 'live("channel", initial)', "documentation": "Subscribe to realtime LiveHub updates"},
    {"label": "call", "kind": 3, "detail": "data, status, error, loading, run, progress, error_data, code = call(url)", "documentation": "Reactive external HTTP / upload / async wrapper (zero async/await)"},
    {"label": "navigate", "kind": 3, "detail": "navigate(url, shallow=False)", "documentation": "SPA or shallow URL navigation"},
    {"label": "Page.title", "kind": 2, "detail": "Page.title(text)", "documentation": "Set SSR + reactive document.title"},
    {"label": "Page.head", "kind": 2, "detail": "Page.head(html)", "documentation": "Set SSR + reactive <head> tags"},
    {"label": "Page.meta", "kind": 2, "detail": 'Page.meta("description", text)', "documentation": "Emit <meta> tag into page <head>"},
    {"label": "Page.path", "kind": 2, "detail": "Page.path()", "documentation": "Reactive current pathname"},
    {"label": "Page.redirect", "kind": 2, "detail": "Page.redirect(url)", "documentation": "Server or reactive client redirect"},
    {"label": "z_index", "kind": 3, "detail": 'z_index("modal")', "documentation": "Semantic z-index layer value"},
    {"label": "z_index_next", "kind": 3, "detail": 'z_index_next("modal")', "documentation": "Allocate next stacking layer value"},
    {"label": "z_index_release", "kind": 3, "detail": 'z_index_release("modal", val)', "documentation": "Release allocated z-index value"},
    {"label": "validate", "kind": 3, "detail": "validate(data, rules)", "documentation": "Validate params and return clean dict (HTTP 422 on error)"},
    {"label": "@route", "kind": 14, "detail": '@route("/path", method="GET")', "documentation": "Attach explicit HTTP route to a component or endpoint"},
    {"label": "@auth", "kind": 14, "detail": '@auth("admin")', "documentation": "Require authentication / ability on endpoint or server RPC"},
    {"label": "@rate_limit", "kind": 14, "detail": "@rate_limit(max=30, per=60)", "documentation": "Apply sliding-window rate limit to server RPC"},
    {"label": "@service", "kind": 14, "detail": '@service("billing")', "documentation": "Mark server function for `--split` microservice offload"},
    {"label": "@admin", "kind": 14, "detail": '@admin(group="Users", type=Admin.TABLE)', "documentation": "Expose endpoint or RPC in the built-in `/_lyn/admin` console"},
    {"label": "@permission", "kind": 14, "detail": '@permission("tasks.delete", label="Delete Tasks")', "documentation": "Declare and enforce a granular RBAC Permission Object"},
    {"label": "is_allowed", "kind": 3, "detail": 'is_allowed("tasks.create")', "documentation": "Check whether the active user holds a granular Permission Object (SSR + browser JS)"},
    {"label": "isAllowed", "kind": 3, "detail": 'isAllowed("tasks.create")', "documentation": "CamelCase alias for `is_allowed()` (SSR + browser JS)"},
]


class LspServer:
    def __init__(self, *, inp: BinaryIO | None = None, out: BinaryIO | None = None) -> None:
        self._in = inp or sys.stdin.buffer
        self._out = out or sys.stdout.buffer
        self._documents: dict[str, str] = {}
        self._shutdown = False
        self._logged: set[str] = set()

    def run(self) -> None:
        while True:
            msg = self._read_message()
            if msg is None:
                break
            resp = self.handle_message(msg)
            if resp is not None:
                self._write_message(resp)
            if msg.get("method") == "exit":
                break

    def handle_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        method = msg.get("method")
        msg_id = msg.get("id")
        params = msg.get("params") or {}

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "capabilities": {
                        "textDocumentSync": 1,
                        "documentSymbolProvider": True,
                        "hoverProvider": True,
                        "completionProvider": {"triggerCharacters": [".", "<", "{", "@"]},
                    },
                    "serverInfo": {"name": "lynpy-lsp", "version": VERSION},
                },
            }
        if method == "initialized":
            return None
        if method == "shutdown":
            self._shutdown = True
            return {"jsonrpc": "2.0", "id": msg_id, "result": None}
        if method == "textDocument/didOpen":
            td = params.get("textDocument") or {}
            uri = str(td.get("uri", ""))
            self._documents[uri] = str(td.get("text", ""))
            self._publish_diagnostics(uri, self._documents[uri])
            return None
        if method == "textDocument/didChange":
            uri = str((params.get("textDocument") or {}).get("uri", ""))
            changes = params.get("contentChanges") or []
            if changes:
                self._documents[uri] = str(changes[-1].get("text", ""))
            self._publish_diagnostics(uri, self._documents.get(uri, ""))
            return None
        if method == "textDocument/didClose":
            uri = str((params.get("textDocument") or {}).get("uri", ""))
            self._documents.pop(uri, None)
            # (what the editor shows for a closed file goes away with it)
            self._write_message(
                {"jsonrpc": "2.0", "method": "textDocument/publishDiagnostics", "params": {"uri": uri, "diagnostics": []}}
            )
            return None
        if method == "textDocument/documentSymbol":
            uri = str((params.get("textDocument") or {}).get("uri", ""))
            return {"jsonrpc": "2.0", "id": msg_id, "result": self.document_symbols(uri)}
        if method == "textDocument/completion":
            return {"jsonrpc": "2.0", "id": msg_id, "result": COMPLETIONS}
        if method == "textDocument/hover":
            uri = str((params.get("textDocument") or {}).get("uri", ""))
            pos = params.get("position") or {}
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": self.hover_at(uri, int(pos.get("line", 0)), int(pos.get("character", 0))),
            }
        if msg_id is not None:
            return {"jsonrpc": "2.0", "id": msg_id, "result": None}
        return None

    def analyze_diagnostics(self, uri: str, text: str) -> list[dict[str, Any]]:
        file_path = re.sub(r"^file://", "", uri)
        try:
            with warnings.catch_warnings():  # (Python's warnings are reported below, at their lines)
                warnings.simplefilter("ignore")
                compiled = FileCompiler.compile_source(text, file=file_path)  # all of it: the browser code has errors of its own
        except CompileError as exc:
            line = max(0, exc.line - 1)
            col = max(0, exc.col - 1)
            return [
                {
                    "range": {
                        "start": {"line": line, "character": col},
                        "end": {"line": line, "character": col + 1},
                    },
                    "severity": 1,
                    "source": "lyn-python",
                    "message": exc.raw_message,
                }
            ]
        except Exception as exc:  # noqa: BLE001 - a bug in the compiler mustn't stop the server
            self._log_once("compile", f"lynpy lsp: the compiler failed on {file_path}: {type(exc).__name__}: {exc}")
            return []
        # What Python says about the module Lyn compiled the file to: syntax it rejects, names nothing defines
        try:
            return host_diagnostics(compiled.python_code, text, file_path)
        except Exception as exc:  # noqa: BLE001
            self._log_once("python", f"lynpy lsp: the Python check failed on {file_path}: {type(exc).__name__}: {exc}")
            return []

    def _log_once(self, key: str, message: str) -> None:
        if key not in self._logged:
            self._logged.add(key)
            print(message, file=sys.stderr, flush=True)

    def document_symbols(self, uri: str) -> list[dict[str, Any]]:
        text = self._documents.get(uri, "")
        try:
            analysis = Analyzer(text, file=uri).analyze()
        except CompileError:
            return []

        syms: list[dict[str, Any]] = []
        for c in analysis.components:
            ln = max(0, c.line - 1)
            syms.append(
                {
                    "name": c.name,
                    "detail": "Lyn Component (interactive)" if c.is_interactive else "Lyn Component (static, 0 JS)",
                    "kind": 5,
                    "range": {"start": {"line": ln, "character": 0}, "end": {"line": ln, "character": len(c.name) + 4}},
                    "selectionRange": {"start": {"line": ln, "character": 4}, "end": {"line": ln, "character": len(c.name) + 4}},
                }
            )
        for f in analysis.functions:
            ln = max(0, f.line - 1)
            if f.route:
                detail = f"Endpoint {'|'.join(f.route.methods)} {f.route.path}"
            elif f.called_from_handlers:
                detail = "Server Function (RPC)"
            elif f.can_run_in_browser:
                detail = "Helper (compiled to JS)"
            else:
                detail = "Server Helper"
            syms.append(
                {
                    "name": f.name,
                    "detail": detail,
                    "kind": 12,
                    "range": {"start": {"line": ln, "character": 0}, "end": {"line": ln, "character": len(f.name) + 4}},
                    "selectionRange": {"start": {"line": ln, "character": 4}, "end": {"line": ln, "character": len(f.name) + 4}},
                }
            )
        return syms

    def hover_at(self, uri: str, line: int, col: int) -> dict[str, Any] | None:
        text = self._documents.get(uri, "")
        lines = text.splitlines()
        if line < 0 or line >= len(lines):
            return None
        ln = lines[line]
        left_m = re.search(r"[@A-Za-z0-9_.]+$", ln[:col])
        right_m = re.match(r"^[A-Za-z0-9_]+", ln[col:])
        word = (left_m.group(0) if left_m else "") + (right_m.group(0) if right_m else "")
        if not word:
            return None
        for item in COMPLETIONS:
            if item["label"] == word:
                return {
                    "contents": {
                        "kind": "markdown",
                        "value": f"```python\n{item['detail']}\n```\n\n{item['documentation']}",
                    }
                }
        return None

    def _publish_diagnostics(self, uri: str, text: str) -> None:
        self._write_message(
            {
                "jsonrpc": "2.0",
                "method": "textDocument/publishDiagnostics",
                "params": {"uri": uri, "diagnostics": self.analyze_diagnostics(uri, text)},
            }
        )

    def _read_message(self) -> dict[str, Any] | None:
        content_length: int | None = None
        while True:
            line = self._in.readline()
            if not line:
                return None
            if line in (b"\r\n", b"\n"):
                break
            m = re.match(rb"^Content-Length:\s*(\d+)", line, re.IGNORECASE)
            if m:
                content_length = int(m.group(1))
        if content_length is None:
            return None
        body = self._in.read(content_length)
        if not body:
            return None
        try:
            return json.loads(body.decode("utf-8"))
        except Exception:
            return None

    def _write_message(self, obj: dict[str, Any]) -> None:
        payload = json.dumps(obj).encode("utf-8")
        self._out.write(f"Content-Length: {len(payload)}\r\n\r\n".encode("ascii") + payload)
        self._out.flush()
