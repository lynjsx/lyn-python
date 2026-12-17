"""Command-line interface for lyn-python (`lynpy`)."""

from __future__ import annotations

import io
import json
import os
import platform
import sys
import time
from typing import Any, TextIO

from .compiler.file_compiler import FileCompiler
from .config import Config
from .errors import CompileError
from .http.app import App
from .http.dev_server import DevServer
from .lsp.server import LspServer
from .project import Project
from .queue import Queue
from .schedule import Schedule
from .ui import UiError, UiKit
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
        if cmd in ("ui:list", "ui:add", "ui:export", "ui:install"):
            try:
                return getattr(self, "_cmd_" + cmd.replace(":", "_"))()
            except UiError as exc:
                print(f"Error: {exc}", file=sys.stderr)
                return 1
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

    @staticmethod
    def _new_file(path: str) -> TextIO:
        """A new file to write to. One that is there already keeps its content: `lynpy new .` in an app is a slip."""
        if os.path.lexists(path):
            print(f"Kept existing {path}")
            return io.StringIO()
        return open(path, "x", encoding="utf-8")

    def _cmd_new(self) -> int:
        pos, _opts = self._parse_opts(self._argv)
        if not pos:
            print("Usage: lynpy new <directory>", file=sys.stderr)
            return 1

        target = os.path.abspath(pos[0])
        os.makedirs(os.path.join(target, "ui", "pages"), exist_ok=True)
        os.makedirs(os.path.join(target, "public"), exist_ok=True)

        with self._new_file(os.path.join(target, "lyn.json")) as fh:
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

        with self._new_file(os.path.join(target, "public", "style.css")) as fh:
            fh.write(
                "body { font-family: system-ui, -apple-system, sans-serif; margin: 0; background: #0f172a; color: #e2e8f0; }\n"
                "header { background: #1e293b; border-bottom: 1px solid #334155; padding: 14px 24px; display: flex; gap: 16px; align-items: center; }\n"
                "header a { color: #93c5fd; text-decoration: none; font-weight: 600; }\n"
                "main { max-width: 820px; margin: 32px auto; padding: 0 20px; }\n"
                ".card { background: #1e293b; border: 1px solid #334155; border-radius: 10px; padding: 24px; }\n"
                "button { background: #2563eb; color: white; border: none; border-radius: 6px; padding: 8px 14px; font-weight: 600; cursor: pointer; }\n"
                "input { background: #0f172a; border: 1px solid #475569; color: #f8fafc; padding: 8px 12px; border-radius: 6px; }\n"
            )

        with self._new_file(os.path.join(target, "ui", "pages", "layout.lynpy")) as fh:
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

        with self._new_file(os.path.join(target, "ui", "pages", "index.lynpy")) as fh:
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

        with self._new_file(os.path.join(target, "ui", "pages", "about.lynpy")) as fh:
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

        try:
            app = App.from_config(target, hot=hot)
        except CompileError as exc:
            # A file that doesn't compile or load: its file:line, as `lynpy check` prints it, not a traceback
            print(str(exc), file=sys.stderr)
            print("Fix it and run lynpy serve again (lynpy check lists every problem).", file=sys.stderr)
            return 1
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

    def _cmd_ui_list(self) -> int:
        _pos, opts = self._parse_opts(self._argv)
        catalog = UiKit.catalog()
        if opts.get("json"):
            print(json.dumps([{k: v for k, v in e.items() if k != "file"} for e in catalog.values()], indent=2))
            return 0
        print("Built-in Lyn UI components:\n")
        for item in catalog.values():
            print(f"  {item['name']:<14} v{item['version']:<6} {item['description']}")
            print(f"  {'':<22}Tags: {', '.join(item['tags'])}\n")
        print("Install into your project: lynpy ui:add <Component> [target] [--force]")
        print("Export your own to share:  lynpy ui:export <file.lynpy> [--out=dist/ui/Name.lyn-ui.json]")
        print("Install a shared bundle:   lynpy ui:install <bundle.lyn-ui.json> [target] [--force]")
        return 0

    def _cmd_ui_add(self) -> int:
        pos, opts = self._parse_opts(self._argv)
        if not pos:
            print("Usage: lynpy ui:add <Component> [target] [--force]", file=sys.stderr)
            return 1
        dest = UiKit.components_dir(pos[1] if len(pos) > 1 else None)
        path = UiKit.add(pos[0], dest, overwrite=bool(opts.get("force")))
        name = os.path.basename(path)[: -len(".lynpy")]
        print(f"Added UI component: {path}")
        print(f"Use it in any page: <{name} ... />")
        return 0

    def _cmd_ui_export(self) -> int:
        pos, opts = self._parse_opts(self._argv)
        if not pos:
            print(
                "Usage: lynpy ui:export <file.lynpy> [--out=path.lyn-ui.json] [--name=...] [--version=1.0.0] "
                "[--author=...] [--description=...] [--tags=a,b]",
                file=sys.stderr,
            )
            return 1
        src = pos[0]
        name = str(opts.get("name") or os.path.basename(src).rsplit(".", 1)[0])
        out = str(opts.get("out") or os.path.join(os.getcwd(), "dist", "ui", name + ".lyn-ui.json"))
        meta: dict[str, Any] = {"name": name}
        for key in ("version", "author", "description", "license"):
            if isinstance(opts.get(key), str):
                meta[key] = opts[key]
        if isinstance(opts.get("tags"), str):
            meta["tags"] = [t.strip() for t in opts["tags"].split(",") if t.strip()]
        bundle = UiKit.export(src, out, meta)
        print(f"Exported shareable UI bundle: {out}")
        print(f"  Components: {', '.join(bundle['components'])}")
        return 0

    def _cmd_ui_install(self) -> int:
        pos, opts = self._parse_opts(self._argv)
        if not pos:
            print("Usage: lynpy ui:install <bundle.lyn-ui.json> [target] [--force]", file=sys.stderr)
            return 1
        dest = UiKit.components_dir(pos[1] if len(pos) > 1 else None)
        path = UiKit.install(pos[0], dest, overwrite=bool(opts.get("force")))
        print(f"Installed UI component: {path}")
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
            "  lynpy ui:list [--json]                          List built-in UI components (DataTable, CrudPanel, ...)\n"
            "  lynpy ui:add <Component> [target] [--force]     Copy a built-in UI component into ui/components/\n"
            "  lynpy ui:export <file.lynpy> [--out=...]        Package a component as a shareable .lyn-ui.json bundle\n"
            "  lynpy ui:install <bundle.lyn-ui.json> [target]  Install a shared .lyn-ui.json bundle\n"
        )


def main() -> None:
    raise SystemExit(Cli.run())
