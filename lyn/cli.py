"""Command-line interface for lyn-python (`lynpy`)."""

from __future__ import annotations

import errno
import glob
import json
import os
import platform
import re
import shlex
import signal
import sys
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

from . import task_runs
from ._sources import EXTENSIONS, stem
from ._sources import extension as source_extension
from ._sources import target as source_target
from .activity_store import ActivityStore
from .compiler.file_compiler import FileCompiler
from .config import Config, ConfigError
from .db import Db, DbError
from .env import Env
from .errors import CompileError, LynError
from .http.app import App
from .http.dev_server import DevServer
from .lsp.server import LspServer
from .migrations import Migrator
from .model import plural, snake
from .project import Project
from .queue import Queue
from .scaffold import (
    PRESETS, ScaffoldError, app_name, entry_file, generate_crud, migration, new_project, sql_migration,
)
from .schedule import Schedule
from .service import Service, ServiceError
from .split import Split, follow_parent, stop_on_signals
from .ui import UiError, UiKit
from .version import VERSION


class UsageError(LynError):
    """A command that can't be done as it is written."""


class Cli:
    @classmethod
    def run(cls, argv: list[str] | None = None) -> int:
        return cls(list(sys.argv[1:] if argv is None else argv)).execute()

    def __init__(self, argv: list[str]) -> None:
        self._argv = list(argv)

    # The options of each command: True takes a value (`--port 80` or `--port=80`), False none, so that the word after
    # it is an argument. (`lsp` takes whatever an editor passes, --stdio for one.)
    COMMANDS: dict[str, dict[str, bool]] = {
        "new": {"preset": True, "ext": True, **{p: False for p in PRESETS}},
        "serve": {"host": True, "port": True, "hot": False, "no-hot": False, "split": True, "only": True,
                  "replicas": True, "split-port": True},
        "check": {"format": True},
        "list": {"json": False},
        "compile": {},
        "cache": {},
        "clear": {},
        "build": {},
        "split:plan": {"json": False},
        "migrate": {},
        "migrate:rollback": {"steps": True},
        "migrate:status": {},
        "make:migration": {"sql": False},
        "make:page": {},
        "make:component": {},
        "make:model": {},
        "make:crud": {"fields": True, "ability": True, "public": False, "force": False, "virtual": False},
        "queue:work": {"once": False},
        "queue:status": {"json": False},
        "queue:failed": {"json": False},
        "queue:retry": {"all": False},
        "schedule:run": {"studio": True},
        "schedule:work": {},
        "schedule:list": {},
        "ui:list": {"json": False},
        "ui:add": {"force": False},
        "ui:export": {"out": True, "name": True, "version": True, "author": True, "description": True, "license": True,
                      "tags": True},
        "ui:install": {"force": False},
    }

    def execute(self) -> int:
        cmd = self._argv.pop(0) if self._argv else "help"
        if cmd == "lsp":
            return self._cmd_lsp()
        if cmd in ("version", "-v", "--version"):
            print(f"lyn-python {VERSION} (Python {platform.python_version()})")
            return 0
        if cmd not in self.COMMANDS:
            if cmd not in ("help", "-h", "--help"):
                print(f"Unknown command {cmd}", file=sys.stderr)
            self._print_help()
            return 0 if cmd in ("help", "-h", "--help") else 1
        self._cmd = cmd
        try:
            return getattr(self, "_cmd_" + cmd.replace(":", "_"))()
        except (UsageError, UiError, ScaffoldError, ServiceError, DbError, ConfigError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        except CompileError as exc:
            print(str(exc), file=sys.stderr)
            return 1

    def _parse_opts(self, args: list[str]) -> tuple[list[str], dict[str, Any]]:
        known = self.COMMANDS[self._cmd]
        opts: dict[str, Any] = {}
        pos: list[str] = []
        rest = list(args)
        while rest:
            arg = rest.pop(0)
            if not arg.startswith("--"):
                pos.append(arg)
                continue
            name, eq, value = arg[2:].partition("=")
            if name not in known:
                names = ", ".join(f"--{n}" for n in known) or "none"
                raise UsageError(f"lynpy {self._cmd} has no option --{name} (it has: {names})")
            if not known[name]:
                if eq:
                    raise UsageError(f"--{name} takes no value")
                opts[name] = True
            elif eq or (rest and not rest[0].startswith("--")):
                opts[name] = value if eq else rest.pop(0)
            else:
                raise UsageError(f"--{name} needs a value: --{name}=...")
        return pos, opts

    @staticmethod
    def _number(opts: dict[str, Any], name: str, default: int) -> int:
        value = str(opts.get(name, default))
        if not value.isascii() or not value.isdigit():
            raise UsageError(f"--{name} is a number, not {value!r}")
        return int(value)

    def _target(self, usage: str = "") -> tuple[str, list[str], dict[str, Any]]:
        """The app's folder: the argument after the ones `usage` names, else the current folder."""
        pos, opts = self._parse_opts(self._argv)
        wanted = usage.count("<")
        if len(pos) < wanted or len(pos) > wanted + 1:
            raise UsageError(f"Usage: lynpy {self._cmd} {usage}{' ' if usage else ''}[target]")
        if len(pos) > wanted and not os.path.exists(pos[wanted]):
            raise UsageError(f"There is no folder {pos[wanted]}")
        return (pos[wanted] if len(pos) > wanted else os.getcwd()), pos[:wanted], opts

    @staticmethod
    def _write_new(path: str, content: str, mode: int = 0o666) -> bool:
        """Writes a new file. One that is there already keeps its content: `lynpy new .` in an app is a slip."""
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if os.path.lexists(path):
            print(f"Kept existing {path}")
            return False
        with open(path, "x", encoding="utf-8", opener=lambda p, flags: os.open(p, flags, mode)) as fh:
            fh.write(content)
        return True

    def _cmd_new(self) -> int:
        pos, opts = self._parse_opts(self._argv)
        asked = [p for p in PRESETS if opts.get(p)] + ([opts["preset"]] if "preset" in opts else [])
        if len(pos) != 1 or len(set(asked)) > 1:
            raise UsageError(f"Usage: lynpy new <directory> [--preset={'|'.join(PRESETS)}] [--ext={'|'.join(EXTENSIONS)}]")
        preset = asked[0] if asked else "minimal"
        if preset not in PRESETS:
            raise UsageError(f"Unknown preset '{preset}': {', '.join(PRESETS)}")
        ext = opts.get("ext", EXTENSIONS[0])
        if ext not in EXTENSIONS:
            raise UsageError(f"Unknown extension '{ext}': Lyn's source files end in {' or '.join('.' + e for e in EXTENSIONS)}")
        target = os.path.abspath(pos[0])
        for name, content in new_project(preset, self._stamp(), app_name(target), ext).items():
            path = os.path.join(target, *name.split("/"))
            if source_extension(path):
                path = source_target(os.path.dirname(path), stem(os.path.basename(path)), ext)
            if name.endswith("_create_users.py") and glob.glob(os.path.join(glob.escape(os.path.dirname(path)), "*_create_users.py")):
                continue
            try:
                self._write_new(path, content, 0o600 if name == ".env" else 0o666)
            except OSError as exc:  # a file where a folder has to be, a folder nobody may write in
                raise UsageError(f"Can't write {path}: {exc.strerror}") from exc
        print(f"Created lyn-python app in {target} (the layout: docs/project-structure.md)")
        if preset == "saas":
            print(f"Make its tables: lynpy migrate {shlex.quote(pos[0])}")
        print(f"Run: lynpy serve {shlex.quote(pos[0])}")
        return 0

    @staticmethod
    def _stamp() -> str:
        return datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")

    def _cmd_serve(self) -> int:
        # --split alone starts every service; --split=NAME makes this process one
        args, every_service = self._argv, False
        if "--split" in args:
            at = args.index("--split")
            if at + 1 == len(args) or args[at + 1].startswith("--") or os.path.isdir(args[at + 1]):
                every_service = True
                del args[at]
        target, _, opts = self._target()
        host = str(opts.get("host", "127.0.0.1"))
        port = self._number(opts, "port", Config.load_file(target).port)
        if port > 65535:
            raise UsageError(f"--port is at most 65535, not {port}")
        replicas, split_port = self._number(opts, "replicas", 1), self._number(opts, "split-port", 0)
        if not every_service and ("replicas" in opts or "split-port" in opts):
            raise UsageError("--replicas and --split-port go with --split")
        hot = bool(opts.get("hot")) or (not opts.get("no-hot") and not Env.is_production())
        split_role = opts.get("split") or opts.get("only")
        if split_role:
            os.environ["LYN_SPLIT_ROLE"] = str(split_role)
            follow_parent()

        try:
            app = App.from_config(target, hot=hot)
        except CompileError as exc:
            # A file that doesn't compile or load: its file:line, as `lynpy check` prints it, not a traceback
            print(str(exc), file=sys.stderr)
            print("Fix it and run lynpy serve again (lynpy check lists every problem).", file=sys.stderr)
            return 1
        ActivityStore.keep_in(app.project.config.cache_path)
        if app.project.config.studio_enabled():
            activity = ActivityStore(app.project.config.cache_path)
            activity.renew()
            activity.prune_mails()
        if split_role:
            print(f"Lyn split service role: {split_role}")
        stop_on_signals()
        split = None
        try:
            if every_service:
                split = self._start_services(app.project, target, max(1, replicas), split_port or None, hot)
            try:
                DevServer(app, host=host, port=port).start()
            except OSError as exc:
                if exc.errno not in (errno.EADDRINUSE, errno.EACCES, errno.EADDRNOTAVAIL):
                    raise
                raise UsageError(f"Can't listen on {host}:{port} ({exc.strerror}). Another port: --port={port + 1 if port < 65535 else 8080}") from exc
        except KeyboardInterrupt:
            pass
        finally:
            if split is not None:
                split.stop()
        return 0

    @staticmethod
    def _start_services(project: Project, target: str, replicas: int, port: int | None, hot: bool) -> Split | None:
        """A process for each service of the app that bootstrap.py gives no address."""
        known = Service.registry()
        services = list(project.server_registry.service_functions())
        for name in services:
            if name in known:
                print(f"Service {name:<12} -> registered in the bootstrap file, not started")
        missing = [name for name in services if name not in known]
        if not missing:
            if not services:
                print('--split: no function has @service("name"), so there is nothing to start')
            return None
        split = Split(target, missing, replicas=replicas, port=port, args=["--hot" if hot else "--no-hot"]).start()
        for name in missing:
            print(f"Service {name:<12} -> {', '.join(n.url for n in split.nodes if n.service == name)}")
        sys.stdout.flush()
        return split

    def _cmd_split_plan(self) -> int:
        target, _, opts = self._target()
        registry = Project.from_config(target).server_registry
        services = registry.service_functions()
        if opts.get("json"):
            print(json.dumps({"services": services}, indent=2))
            return 0
        if not services:
            print('No function has @service("name"): everything runs in one process.')
        for name, fns in services.items():
            print(name + ("  (registered in the bootstrap file)" if name in Service.registry() else ""))
            for fn in fns:
                print(f"  {fn:<28} {'browser and other nodes' if registry.is_registered(fn) else 'other nodes only'}")
        return 0

    # --- database ----------------------------------------------------------------

    def _migrator(self) -> tuple[Migrator, str, dict[str, Any]]:
        target, _, opts = self._target()
        project = Project.from_config(target)
        self._need_database()
        return Migrator(), project.config.migrations_path, opts

    @staticmethod
    def _need_database() -> None:
        if not Db.has_connection():
            raise UsageError(
                'No database: set "database" in lyn.json (e.g. "database/app.sqlite"), or connect one in the file that '
                'lyn.json\'s "bootstrap" names, e.g. Db.connect("database/app.sqlite")'
            )

    def _cmd_migrate(self) -> int:
        migrator, directory, _ = self._migrator()
        ran = migrator.run_dir(directory)
        print("\n".join(f"Migrated: {name}" for name in ran) or "Nothing to migrate.")
        return 0

    def _cmd_migrate_rollback(self) -> int:
        migrator, directory, opts = self._migrator()
        undone = migrator.rollback(directory, steps=self._number(opts, "steps", 1))
        print("\n".join(f"Rolled back: {name}" for name in undone) or "Nothing to roll back.")
        return 0

    def _cmd_migrate_status(self) -> int:
        migrator, directory, _ = self._migrator()
        for row in migrator.status(directory):
            when = f"batch {row['batch']}, {row['applied_at']}" if row["applied_at"] else ""
            print(f"{'ran' if when else 'pending':<8} {row['name']:<45} {when}".rstrip())
        return 0

    def _cmd_make_migration(self) -> int:
        target, (name,), opts = self._target("<name>")
        name = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
        if not name:
            raise UsageError("A migration's name is letters, digits and _: create_posts")
        made = re.fullmatch(r"create_([a-z_][a-z0-9_]*)", name)
        table = made.group(1) if made else None
        body = sql_migration(table) if opts.get("sql") else migration(table)
        path = os.path.join(Config.load_file(target).migrations_path, f"{self._stamp()}_{name}.{'sql' if opts.get('sql') else 'py'}")
        if self._write_new(path, body):
            print(f"Created {path}")
        return 0

    # --- make: -------------------------------------------------------------------

    def _make(self, kind: str) -> int:
        target, (raw,), _ = self._target("<Name>")
        *folders, last = [p for p in raw.split("/") if p] or [""]
        name = "".join(p[:1].upper() + p[1:] for p in re.split(r"[_\-\s]+", last))
        if not re.fullmatch(r"[A-Z][A-Za-z0-9]*", name) or not all(re.fullmatch(r"[A-Za-z0-9_-]+", f) for f in folders):
            raise UsageError(f"'{raw}' can't be a name: letters and digits, e.g. {'admin/' if kind == 'page' else ''}BlogPost")
        if folders and kind != "page":
            raise UsageError(f"A {kind} has no folder in its name: lynpy make:{kind} {name}")
        cfg = Config.load_file(target)
        css = snake(name).replace("_", "-")
        if kind == "page":
            if cfg.pages_path is None:
                raise UsageError('This app has no pages folder ("pages" in lyn.json)')
            path = source_target(os.path.join(cfg.pages_path, *folders), snake(name), cfg.extension)
            body = f'def {name}():\n    Page.title("{name}")\n    return <section><h1>{name}</h1></section>\n'
        elif kind == "component":
            path = source_target(UiKit.components_dir(cfg.root), name, cfg.extension)
            body = f'def {name}(children=None):\n    return <div class="{css}">{{children}}</div>\n'
        else:
            path = os.path.join(cfg.root, "app", "models", f"{snake(name)}.py")
            body = (
                f'from lyn import Db\n\n\nclass {name}(Db.Model):\n    table_name = "{plural(snake(name))}"\n'
                "    fillable = []  # the columns create() and update_by_id() may set\n"
            )
        if self._write_new(path, body):
            print(f"Created {path}")
            if kind == "model":
                print(f"Use it: from app.models.{snake(name)} import {name}")
        return 0

    def _cmd_make_page(self) -> int:
        return self._make("page")

    def _cmd_make_component(self) -> int:
        return self._make("component")

    def _cmd_make_model(self) -> int:
        return self._make("model")

    def _cmd_make_crud(self) -> int:
        """Reads the table (or makes it, from --fields), and writes ui/pages/<table>.lynpy behind sign-in."""
        target, (model,), opts = self._target("<Model>")
        if opts.get("ability") and opts.get("public"):
            raise UsageError("--ability and --public exclude each other")
        project = Project.from_config(target)
        self._need_database()
        ability = opts.get("ability")
        guard = "" if opts.get("public") else f"@auth({json.dumps(ability)})" if ability else "@auth"
        try:
            res = generate_crud(
                project,
                model,
                fields=opts.get("fields"),
                virtual=bool(opts.get("virtual")),
                guard=guard,
                overwrite=bool(opts.get("force")),
                stamp=self._stamp(),
            )
        except ScaffoldError as exc:
            raise UsageError(str(exc)) from exc
        if res["migration"]:
            print(f"Created {res['migration']}, and the table {res['table']}")
        print(f"Created {res['path']}: open {res['route']}")
        if res["left_out"]:
            print(f"Left out (name them in --fields if the page may show and change them): {', '.join(res['left_out'])}")  # type: ignore[arg-type]
        print(
            "Anyone can open it and change the rows." if not guard
            else f"It asks for sign-in ({guard}). No sign-in in the app yet? lynpy new --preset=saas shows one."
        )
        return 0

    # --- queue and schedule ------------------------------------------------------

    @staticmethod
    def _worker(target: str) -> None:
        """The app, in a process that sends its mails and runs its tasks: in development, Studio's list has them."""
        project = Project.from_config(target)
        ActivityStore.keep_in(project.config.cache_path)

    def _cmd_queue_work(self) -> int:
        target, _, opts = self._target()
        self._worker(target)
        if opts.get("once"):
            print(f"Processed {len(Queue.work_all())} job(s).")
            return 0
        print("Lyn Python queue worker started (Ctrl+C to stop)...", flush=True)
        with self._stopping() as stopping:
            Queue.work(stop=stopping.is_set)
        print("Worker stopped.")
        return 0

    @staticmethod
    @contextmanager
    def _stopping() -> Iterator[threading.Event]:
        """An event set at the first SIGTERM or Ctrl+C, so that the job that runs is finished; a second one stops at once."""
        stopping = threading.Event()

        def stop(signum: int, _frame: Any) -> None:
            stopping.set()
            signal.signal(signum, signal.SIG_DFL)

        main = threading.current_thread() is threading.main_thread()
        before = {signum: signal.signal(signum, stop) for signum in (signal.SIGTERM, signal.SIGINT)} if main else {}
        try:
            yield stopping
        finally:
            for signum, handler in before.items():
                signal.signal(signum, handler)

    def _cmd_queue_status(self) -> int:
        target, _, opts = self._target()
        Project.from_config(target)
        stats = Queue.stats()
        print(json.dumps(stats, default=str) if opts.get("json") else "  ".join(f"{k}: {v}" for k, v in stats.items() if k != "recent"))
        return 0

    def _cmd_queue_failed(self) -> int:
        target, _, opts = self._target()
        Project.from_config(target)
        jobs = Queue.failed_jobs()
        if opts.get("json"):
            print(json.dumps(jobs, default=str))
        elif not jobs:
            print("No failed jobs.")
        else:
            for job in jobs:
                print(f"{job['id']}  {job['name']}  attempts {job['attempts']}/{job['max_attempts']}  {job['error']}")
        return 0

    def _cmd_queue_retry(self) -> int:
        every = "--all" in self._argv
        target, ids, _ = self._target("" if every else "<job_id>")
        Project.from_config(target)
        count = Queue.retry_failed(*ids)
        if not every and not count:
            raise UsageError(f"Not a failed job: {ids[0]}")
        print(f"Queued again: {count} job(s)")
        return 0

    def _cmd_schedule_run(self) -> int:
        target, _, opts = self._target()
        self._worker(target)
        if "studio" in opts:  # Studio's Run now: one task, and the file its id is in
            task_runs.child(target, str(opts["studio"]))
            return 0
        ran = Schedule.run_due()
        print("No scheduled task ran." if not ran else f"Ran scheduled task(s): {', '.join(ran)}")
        return 0

    def _cmd_schedule_work(self) -> int:
        target, _, _opts = self._target()
        self._worker(target)
        print(f"Lyn Python scheduler started: {len(Schedule.tasks())} task(s), checked every minute (Ctrl+C to stop)...", flush=True)
        with self._stopping() as stopping:
            Schedule.work(stop=stopping.is_set, sleep=stopping.wait)
        print("Scheduler stopped.")
        return 0

    def _cmd_schedule_list(self) -> int:
        target, _, _opts = self._target()
        Project.from_config(target)
        tasks = Schedule.tasks()
        if not tasks:
            print("No scheduled tasks.")
        for task in tasks:
            try:
                nxt = Schedule.next_runs(task)
            except ValueError as exc:
                print(f"{task.name:<24} never runs: {exc}")
                continue
            print(f"{task.name:<24} {task.expression:<16} next {nxt[0].strftime('%Y-%m-%d %H:%M %Z').strip() if nxt else '-'}")
        return 0

    # --- build -------------------------------------------------------------------

    def _cmd_build(self) -> int:
        """Checks every file, fills the cache, and writes the entry files of a WSGI and an ASGI server."""
        target, _, _opts = self._target()
        project = Project(Config.load_file(target, report=False))
        errors = [*project.config.problems, *project.check()]
        for err in errors:
            print(str(err), file=sys.stderr)
        if errors:
            print(f"Not built: {len(errors)} error(s)", file=sys.stderr)
            return 1
        count = project.write_cache()
        print(f"Compiled {count} files into {project.config.cache_path}")
        for name in ("wsgi", "asgi"):
            path = os.path.join(project.config.root, f"{name}.py")
            if not os.path.lexists(path):
                self._write_new(path, entry_file(name))
                print(f"Created {path}")
        if not (os.environ.get("LYN_APP_SECRET") or os.environ.get("APP_KEY")):
            print("Set APP_KEY (or LYN_APP_SECRET) in production: sessions and signed links need it.")
        if not Queue.is_shared():
            print("Jobs stay in the process that queued them: Queue.use_database() hands them to lynpy queue:work.")
        print("Start it: LYN_ENV=production gunicorn wsgi:application   (or: LYN_ENV=production uvicorn asgi:app)")
        return 0

    def _cmd_check(self) -> int:
        target, _, opts = self._target()
        fmt = str(opts.get("format", "text"))
        errors: list[CompileError] = []
        try:
            cfg = Config.load_file(target, report=False)
            config_file = target if os.path.isfile(target) else os.path.join(cfg.root, "lyn.json")
            errors = [CompileError(p.removeprefix(f"{config_file}: "), file=config_file, line=1) for p in cfg.problems]
            project = Project(cfg)
            errors += project.check()
        except CompileError as exc:
            errors.append(exc)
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
        target, _, opts = self._target()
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
        target, _, _opts = self._target()
        project = Project(Config.load_file(target, report=False))
        if project.config.problems:
            for problem in project.config.problems:
                print(problem, file=sys.stderr)
            return 1
        count = project.write_cache()
        print(f"Compiled {count} files into {project.config.cache_path}")
        return 0

    def _cmd_clear(self) -> int:
        target, _, _opts = self._target()
        project = Project.from_config(target)
        try:
            project.clear_cache()
        except LynError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        path = project.config.cache_path
        print(f"Cleared {path}" + (" (files that aren't Lyn's stay)" if os.path.isdir(path) and not os.path.islink(path) else ""))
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
        target, (component,), opts = self._target("<Component>")
        cfg = Config.load_file(target)
        path = UiKit.add(component, UiKit.components_dir(target), overwrite=bool(opts.get("force")), extension=cfg.extension)
        name = stem(os.path.basename(path))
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
        name = str(opts.get("name") or stem(os.path.basename(src)))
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
        target, (bundle,), opts = self._target("<bundle.lyn-ui.json>")
        cfg = Config.load_file(target)
        path = UiKit.install(
            bundle, UiKit.components_dir(target), overwrite=bool(opts.get("force")), have=UiKit.names_in(target), extension=cfg.extension
        )
        print(f"Installed UI component: {path}")
        return 0

    @staticmethod
    def _print_help() -> None:
        print(
            f"lyn-python {VERSION} — JSX-in-Python (.lynpy) reactive full-stack framework\n\n"
            "Usage:\n"
            "  lynpy new <dir> [--preset=minimal|api|saas] [--ext=lynpy|lpy]\n"
            "                                                  Scaffold a new lyn-python project\n"
            "  lynpy serve [target] [--port 8080] [--no-hot]   Start dev server with hot reload & Lyn Studio\n"
            "  lynpy serve [target] --split [--replicas=N]     The same, with a process for each @service of the app\n"
            "  lynpy serve [target] --split=NAME               Be the node of one service\n"
            "  lynpy split:plan [target] [--json]              List the app's services and their functions\n"
            "  lynpy check [target] [--format=text|json|github] Static-check all .lynpy files\n"
            "  lynpy build [target]                            Check, fill the cache, write wsgi.py and asgi.py\n"
            "  lynpy list [target] [--json]                    List pages, endpoints, components, and server RPCs\n"
            "  lynpy compile <file.lynpy>                      Inspect compiled Python & JS for a .lynpy file\n"
            "  lynpy cache [target] / clear [target]           Precompile or clear .lyn-cache\n"
            "  lynpy make:page|component|model <Name> [target] Write a new page, component or model\n"
            "  lynpy make:crud <Model> [target] [--fields=...] [--ability=NAME | --public] [--virtual] [--force]\n"
            "                                                  Write a page that edits a table, behind sign-in\n"
            "  lynpy make:migration <name> [target] [--sql]    Write a migration in database/migrations\n"
            "  lynpy migrate [target]                          Apply the migrations that aren't yet\n"
            "  lynpy migrate:rollback [target] [--steps=N]     Undo the last batch (or the last N)\n"
            "  lynpy migrate:status [target]                   List the migrations and when they ran\n"
            "  lynpy queue:work [target] [--once]              Run durable background job queue worker\n"
            "  lynpy queue:status|queue:failed [target] [--json] Count the jobs, or list the failed ones\n"
            "  lynpy queue:retry <job_id>|--all [target]       Queue failed jobs again\n"
            "  lynpy schedule:run [target]                     Execute due cron scheduled tasks\n"
            "  lynpy schedule:work [target]                    Keep running, and execute them every minute\n"
            "  lynpy schedule:list [target]                    List the tasks and when they run next\n"
            "  lynpy lsp                                       Start stdio Language Server Protocol (LSP 3.17) server\n"
            "  lynpy ui:list [--json]                          List built-in UI components (DataTable, CrudPanel, ...)\n"
            "  lynpy ui:add <Component> [target] [--force]     Copy a built-in UI component into ui/components/\n"
            "  lynpy ui:export <file.lynpy> [--out=...]        Package a component as a shareable .lyn-ui.json bundle\n"
            "  lynpy ui:install <bundle.lyn-ui.json> [target]  Install a shared .lyn-ui.json bundle\n"
        )


def main() -> None:
    raise SystemExit(Cli.run())
