"""Command-line interface for lyn-python (`lynpy`)."""

from __future__ import annotations

import json
import os
import platform
import sys
import time
from typing import Any

from .compiler.file_compiler import FileCompiler
from .config import Config
from .errors import CompileError
from .http.app import App
from .http.dev_server import DevServer
from .lsp.server import LspServer
from .project import Project
from .queue import Queue
from .schedule import Schedule
from .version import VERSION


class Cli:
    @classmethod
    def run(cls, argv: list[str] | None = None) -> int:
        return cls(list(sys.argv[1:] if argv is None else argv)).execute()

    def __init__(self, argv: list[str]) -> None:
        self._argv = list(argv)

    def execute(self) -> int:
        cmd = self._argv.pop(0) if self._argv else "help"
        if cmd == "new":
            return self._cmd_new()
        if cmd == "serve":
            return self._cmd_serve()
        if cmd == "check":
            return self._cmd_check()
        if cmd == "list":
            return self._cmd_list()
        if cmd == "compile":
            return self._cmd_compile()
        if cmd == "cache":
            return self._cmd_cache()
        if cmd == "clear":
            return self._cmd_clear()
        if cmd == "queue:work":
            return self._cmd_queue_work()
        if cmd == "schedule:run":
            return self._cmd_schedule_run()
        if cmd == "lsp":
            return self._cmd_lsp()
        if cmd in ("version", "-v", "--version"):
            print(f"lyn-python {VERSION} (Python {platform.python_version()})")
            return 0
        self._print_help()
        return 0 if cmd in ("help", "-h", "--help") else 1

    @staticmethod
    def _parse_opts(args: list[str]) -> tuple[list[str], dict[str, Any]]:
        opts: dict[str, Any] = {}
        pos: list[str] = []
        i = 0
        while i < len(args):
            a = args[i]
            if a.startswith("--"):
                body = a[2:]
                if "=" in body:
                    k, v = body.split("=", 1)
                    opts[k] = v
                elif i + 1 < len(args) and not args[i + 1].startswith("--"):
                    opts[body] = args[i + 1]
                    i += 1
                else:
                    opts[body] = True
            else:
                pos.append(a)
            i += 1
        return pos, opts

    def _cmd_new(self) -> int:
        pos, _opts = self._parse_opts(self._argv)
        if not pos:
            print("Usage: lynpy new <directory>", file=sys.stderr)
            return 1

        target = os.path.abspath(pos[0])
        os.makedirs(os.path.join(target, "ui", "pages"), exist_ok=True)
        os.makedirs(os.path.join(target, "public"), exist_ok=True)

        with open(os.path.join(target, "lyn.json"), "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "sources": ["ui"],
                    "pages": "ui/pages",
                    "cache": ".lyn-cache",
                    "navigation": "spa",
                    "public": "public",
                },
                fh,
                indent=2,
            )
            fh.write("\n")

        with open(os.path.join(target, "public", "style.css"), "w", encoding="utf-8") as fh:
            fh.write(
                "body { font-family: system-ui, -apple-system, sans-serif; margin: 0; background: #0f172a; color: #e2e8f0; }\n"
                "header { background: #1e293b; border-bottom: 1px solid #334155; padding: 14px 24px; display: flex; gap: 16px; align-items: center; }\n"
                "header a { color: #93c5fd; text-decoration: none; font-weight: 600; }\n"
                "main { max-width: 820px; margin: 32px auto; padding: 0 20px; }\n"
                ".card { background: #1e293b; border: 1px solid #334155; border-radius: 10px; padding: 24px; }\n"
                "button { background: #2563eb; color: white; border: none; border-radius: 6px; padding: 8px 14px; font-weight: 600; cursor: pointer; }\n"
                "input { background: #0f172a; border: 1px solid #475569; color: #f8fafc; padding: 8px 12px; border-radius: 6px; }\n"
            )

        with open(os.path.join(target, "ui", "pages", "layout.lynpy"), "w", encoding="utf-8") as fh:
            fh.write(
                'def Layout(children=None):\n'
                '    Page.head(\'<link rel="stylesheet" href="/style.css">\')\n'
                '    return (\n'
                '        <div>\n'
                '            <header>\n'
                '                <strong>lyn-python</strong>\n'
                '                <a href="/">Home</a>\n'
                '                <a href="/about">About</a>\n'
                '            </header>\n'
                '            <main>{children}</main>\n'
                '        </div>\n'
                '    )\n'
            )

        with open(os.path.join(target, "ui", "pages", "index.lynpy"), "w", encoding="utf-8") as fh:
            fh.write(
                'import platform\n'
                'from datetime import datetime\n\n'
                'def greet_server(name: str) -> str:\n'
                '    clean = str(name).strip() or "Pythonista"\n'
                '    return f"Hello {clean} from Python {platform.python_version()} at {datetime.now().strftime(\'%H:%M:%S\')}!"\n\n'
                'def Index():\n'
                '    Page.title("Welcome to lyn-python")\n'
                '    count = state(0)\n'
                '    name = state("Python Dev")\n'
                '    reply = state("")\n\n'
                '    def inc():\n'
                '        count += 1\n\n'
                '    def say_hi():\n'
                '        reply = greet_server(name)\n\n'
                '    return (\n'
                '        <section class="card">\n'
                '            <h1>Welcome to lyn-python</h1>\n'
                '            <p>Clicked <strong>{count}</strong> times.</p>\n'
                '            <button onClick={inc}>Increment</button>\n'
                '            <hr />\n'
                '            <div style="display:flex;gap:8px;margin-top:12px">\n'
                '                <input value={name} onInput={lambda e: (name := e.target.value)} />\n'
                '                <button onClick={say_hi}>Call Python Server</button>\n'
                '            </div>\n'
                '            {<p>{reply}</p> if reply != "" else None}\n'
                '        </section>\n'
                '    )\n'
            )

        with open(os.path.join(target, "ui", "pages", "about.lynpy"), "w", encoding="utf-8") as fh:
            fh.write(
                'def About():\n'
                '    Page.title("About — lyn-python")\n'
                '    return (\n'
                '        <section class="card">\n'
                '            <h1>Zero-JS Static Page</h1>\n'
                '            <p>This page has no state or handlers, so it ships 0 bytes of component JavaScript.</p>\n'
                '        </section>\n'
                '    )\n'
            )

        print(f"Created lyn-python app in {target}")
        print(f"Run: lynpy serve {pos[0]}")
        return 0

    def _cmd_serve(self) -> int:
        pos, opts = self._parse_opts(self._argv)
        target = pos[0] if pos else os.getcwd()
        host = str(opts.get("host", "127.0.0.1"))
        port = int(opts.get("port", 8080))
        hot = not bool(opts.get("no-hot"))
        split_role = opts.get("split") or opts.get("only")

        app = App.from_config(target, hot=hot)
        if split_role:
            os.environ["LYN_SPLIT_ROLE"] = str(split_role)
            print(f"Lyn split service role: {split_role}")
        DevServer(app, host=host, port=port).start()
        return 0

    def _cmd_queue_work(self) -> int:
        pos, opts = self._parse_opts(self._argv)
        target = pos[0] if pos else os.getcwd()
        Project.from_config(target)
        if opts.get("once"):
            ran = Queue.work_all()
            print(f"Processed {len(ran)} job(s).")
            return 0
        print("Lyn Python queue worker started (Ctrl+C to stop)...")
        try:
            while True:
                job = Queue.work_next()
                time.sleep(0.05 if job else 0.5)
        except KeyboardInterrupt:
            pass
        return 0

    def _cmd_schedule_run(self) -> int:
        pos, _opts = self._parse_opts(self._argv)
        target = pos[0] if pos else os.getcwd()
        Project.from_config(target)
        ran = Schedule.run_due()
        print("No scheduled tasks due." if not ran else f"Ran scheduled task(s): {', '.join(ran)}")
        return 0

    def _cmd_check(self) -> int:
        pos, opts = self._parse_opts(self._argv)
        target = pos[0] if pos else os.getcwd()
        fmt = str(opts.get("format", "text"))
        try:
            cfg = Config.load_file(target)
            project = Project(cfg)
            errors = project.check()
        except CompileError as exc:
            errors = [exc]
            project = None

        if not errors and project is not None:
            comp_count = len(project.components)
            rpc_count = len(project.server_registry.names())
            ep_count = len(project.endpoint_routes)
            file_count = len(project.compiled_files)
            if fmt == "json":
                print(
                    json.dumps(
                        {
                            "ok": True,
                            "files": file_count,
                            "components": comp_count,
                            "rpcs": rpc_count,
                            "endpoints": ep_count,
                            "errors": [],
                        }
                    )
                )
            else:
                print(
                    f"No problems in {file_count} files ({comp_count} components, "
                    f"{rpc_count} server functions, {ep_count} endpoints)."
                )
            return 0

        if fmt == "json":
            print(
                json.dumps(
                    {
                        "ok": False,
                        "errors": [
                            {"file": e.file, "line": e.line, "col": e.col, "message": e.raw_message}
                            for e in errors
                        ],
                    }
                )
            )
        elif fmt == "github":
            for e in errors:
                print(f"::error file={e.file},line={e.line},col={e.col}::{e.raw_message}")
        else:
            for e in errors:
                print(str(e), file=sys.stderr)
        return 1

    def _cmd_list(self) -> int:
        pos, opts = self._parse_opts(self._argv)
        target = pos[0] if pos else os.getcwd()
        project = Project.from_config(target)

        if opts.get("json"):
            print(
                json.dumps(
                    {
                        "pages": [
                            {"path": r.pattern, "component": r.comp_def.name, "file": r.file}
                            for r in project.page_routes
                        ],
                        "endpoints": [
                            {"methods": r.methods, "path": r.pattern, "fn": r.fn_def.name, "file": r.file}
                            for r in project.endpoint_routes
                        ],
                        "rpcs": project.server_registry.names(),
                        "components": list(project.components.keys()),
                    },
                    indent=2,
                )
            )
            return 0

        print("Pages:")
        for r in project.page_routes:
            print(f"  GET {r.pattern:<24} -> {r.comp_def.name} ({r.file})")
        print("Endpoints:")
        for r in project.endpoint_routes:
            methods = "|".join(r.methods)
            print(f"  {methods:<6} {r.pattern:<21} -> {r.fn_def.name} ({r.file})")
        print(f"Server Functions (RPC): {', '.join(project.server_registry.names())}")
        print(f"Components: {', '.join(project.components.keys())}")
        return 0

    def _cmd_compile(self) -> int:
        pos, _opts = self._parse_opts(self._argv)
        if not pos or not os.path.isfile(pos[0]):
            print("Usage: lynpy compile <file.lynpy>", file=sys.stderr)
            return 1
        cf = FileCompiler.compile_file(pos[0])
        print(f"=== PYTHON ({cf.module_name}) ===")
        print(cf.python_code)
        print(f"=== JS (modules: {', '.join(cf.used_modules)}; py: {', '.join(cf.used_py)}) ===")
        print(cf.js_code if cf.js_code.strip() else "(0 bytes — static component)")
        return 0

    def _cmd_cache(self) -> int:
        pos, _opts = self._parse_opts(self._argv)
        target = pos[0] if pos else os.getcwd()
        project = Project.from_config(target)
        count = project.write_cache()
        print(f"Compiled {count} files into {project.config.cache_path}")
        return 0

    def _cmd_clear(self) -> int:
        pos, _opts = self._parse_opts(self._argv)
        target = pos[0] if pos else os.getcwd()
        project = Project.from_config(target)
        project.clear_cache()
        print(f"Cleared {project.config.cache_path}")
        return 0

    def _cmd_lsp(self) -> int:
        LspServer().run()
        return 0

    @staticmethod
    def _print_help() -> None:
        print(
            f"lyn-python {VERSION} — JSX-in-Python (.lynpy) reactive full-stack framework\n\n"
            "Usage:\n"
            "  lynpy new <dir>                                 Scaffold a new lyn-python project\n"
            "  lynpy serve [target] [--port 8080] [--split=S]  Start dev server with hot reload & Lyn Studio\n"
            "  lynpy check [target] [--format=text|json|github] Static-check all .lynpy files\n"
            "  lynpy list [target] [--json]                    List pages, endpoints, components, and server RPCs\n"
            "  lynpy compile <file.lynpy>                      Inspect compiled Python & JS for a .lynpy file\n"
            "  lynpy cache [target] / clear [target]           Precompile or clear .lyn-cache\n"
            "  lynpy queue:work [target] [--once]              Run durable background job queue worker\n"
            "  lynpy schedule:run [target]                     Execute due cron scheduled tasks\n"
            "  lynpy lsp                                       Start stdio Language Server Protocol (LSP 3.17) server\n"
        )


def main() -> None:
    raise SystemExit(Cli.run())
