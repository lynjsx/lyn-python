"""What the tests of Studio, the Admin Console and lyn.json share: a throwaway app, and requests as a browser sends them."""

from __future__ import annotations

import copy
import glob
import json
import logging
import os
import shutil
import sys
import tempfile
import threading
import unittest
from typing import Any
from unittest.mock import patch

from lyn import App, Auth, Cache, Config, Db, LiveHub, Mail, Middleware, OAuth, Project, Queue, Schedule, Service, Storage
from lyn.activity_store import ActivityStore
from lyn.admin import Admin
from lyn.admin_panel import AdminPanel
from lyn.env import Env
from lyn.http.request import Request
from lyn.http.response import Response
from lyn.permissions import Permissions

SECRET = "devtools-test-secret-32-bytes-or-more!!"
PASSWORD = "correct horse battery"
VARIABLES = (
    "LYN_ENV", "APP_ENV", "LYN_ADMIN_PASSWORD", "LYN_ADMIN_PASSWORD_HASH", "LYN_ADMIN_EMAIL", "LYN_ADMIN_USER",
    "LYN_ADMIN_HOSTS", "LYN_STUDIO_HOSTS", "LYN_TRUSTED_PROXIES", "APP_KEY", "LYN_APP_SECRET",
)  # fmt: skip


class DevtoolsCase(unittest.TestCase):
    """Each test starts with no database, users, jobs, cache or LYN_ variables, and leaves none."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        # Everything temporary is in one folder that goes at the end, with what Lyn itself keeps there ("Run now")
        tmp = tempfile.TemporaryDirectory(prefix="lyn-devtools-", ignore_cleanup_errors=True)
        cls.addClassCleanup(tmp.cleanup)
        for change in (patch.object(tempfile, "tempdir", os.path.realpath(tmp.name)), patch.dict(os.environ, {"TMPDIR": os.path.realpath(tmp.name)})):
            change.start()
            cls.addClassCleanup(change.stop)

    def setUp(self) -> None:
        kept = {k: os.environ.pop(k, None) for k in VARIABLES}
        self.addCleanup(lambda: [os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v) for k, v in kept.items()])
        self.reset()
        self.addCleanup(self.reset)
        Auth.set_secret(SECRET)
        # Refusals and failing jobs are logged, which is what the tests cause
        for name in ("lyn", "lyn.studio", "lyn.config"):
            log = logging.getLogger(name)
            before = log.level
            log.setLevel(logging.CRITICAL)
            self.addCleanup(log.setLevel, before)
        self.root = self.folder()

    @staticmethod
    def reset() -> None:
        for part in (Db, Auth, Queue, Cache, Admin, Permissions, LiveHub, Mail, Middleware, OAuth, Schedule, Service, Storage):
            part.reset()
        ActivityStore.keep_in(None)
        Env.reset_loaded()
        AdminPanel.reset_login_limiter()

    def folder(self) -> str:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return os.path.realpath(tmp.name)

    def write(self, rel: str, text: str | bytes, root: str | None = None) -> str:
        path = os.path.join(root or self.root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(text if isinstance(text, bytes) else text.encode("utf-8"))
        return path

    @staticmethod
    def read(path: str) -> str:
        with open(path, encoding="utf-8") as fh:
            return fh.read()

    def app(self, lyn_json: Any = None, *, files: dict[str, str] | None = None, hot: bool = True) -> App:
        """An app in self.root, as `lynpy serve` runs it."""
        for rel, text in {"ui/pages/index.lynpy": "def Index():\n    return <p>hi</p>\n", **(files or {})}.items():
            self.write(rel, text)
        if lyn_json is not None:
            self.write("lyn.json", lyn_json if isinstance(lyn_json, str) else json.dumps(lyn_json))
        app = App(Project(Config.load_file(self.root)))
        return app.hot() if hot else app

    def users(self, *people: tuple[str, str], connect: bool = True) -> None:
        """A users table with (name, role) rows, each with PASSWORD, and an API token nobody may see."""
        if connect:
            Db.connect(":memory:")
        Db.connection().execute(
            "CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT, email TEXT, password TEXT, role TEXT, api_token TEXT)"
        )
        stored = Auth.hash_password(PASSWORD, iterations=1000)
        for name, role in people:
            Db.table("users").insert(
                {"name": name, "email": f"{name.lower()}@x.io", "password": stored, "role": role, "api_token": f"tok-{name}-9f8e7d"}
            )


def together(*jobs: Any) -> list[Any]:
    """Runs the functions at the same moment; their results (or what they raised) in order."""
    out: list[Any] = [None] * len(jobs)
    gate = threading.Barrier(len(jobs))

    def run(i: int, job: Any) -> None:
        gate.wait()
        try:
            out[i] = job()
        except Exception as exc:
            out[i] = exc

    threads = [threading.Thread(target=run, args=(i, job)) for i, job in enumerate(jobs)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    return out


def measure_demos(test: unittest.TestCase) -> None:
    """Under coverage.py, measures the processes demos run in too. They get none of this one's environment and can't write,
    so here they run without the system's sandbox and may write in their own folder; what the measuring wrote there is
    taken out before the folder goes. (Without coverage.py, as in most of CI's jobs, demos run as they do for people.)"""
    from lyn.ui import studio

    module = sys.modules.get("coverage")
    running = module.Coverage.current() if module is not None and hasattr(module, "Coverage") else None
    if running is None or "COVERAGE_PROCESS_CONFIG" not in os.environ:
        return
    env, rmtree = studio._demo_env, shutil.rmtree
    kept = os.path.dirname(os.path.abspath(running.config.data_file))

    def demo_env(folder: str) -> dict[str, str]:
        config = copy.copy(running.config)
        config.data_file = os.path.join(folder, ".coverage")
        return {**env(folder), "COVERAGE_PROCESS_CONFIG": config.serialize()}

    def command(folder: str) -> list[str]:
        ui = os.path.dirname(studio.__file__)
        code = "import sys; sys.path.insert(0, sys.argv[1]); import _demo_child as c; sys.path.pop(0); c.main(*sys.argv[2:], writes=True)"
        return [sys.executable, "-I", "-B", "-c", code, ui, os.path.dirname(os.path.dirname(ui)), folder]

    def remove(folder: str, **options: Any) -> None:
        for file in glob.glob(os.path.join(glob.escape(folder), ".coverage.*")):
            shutil.move(file, kept)
        rmtree(folder, **options)

    for change in (patch.object(studio, "_demo_env", demo_env), patch.object(studio, "_demo_command", command), patch.object(studio.shutil, "rmtree", remove)):
        change.start()
        test.addCleanup(change.stop)


def call(app: App, method: str, path: str, headers: dict[str, str] | None = None, body: Any = None, peer: str = "127.0.0.1") -> Response:
    raw = body if isinstance(body, bytes) else b"" if body is None else json.dumps(body).encode("utf-8")
    hdrs = {"host": "localhost:8080", **(headers or {})}
    if raw:
        hdrs.setdefault("content-type", "application/json")
    return app.handle(Request.build(method=method, path=path, headers=hdrs, body=raw, remote_ip=peer))


def data(res: Response) -> Any:
    return json.loads(res.body_string)


def cookies(res: Response, before: str = "") -> str:
    """The Cookie header a browser sends after `res`."""
    jar = dict(p.split("=", 1) for p in before.split("; ") if "=" in p)
    lines = [*res.cookies, *([res.headers["set-cookie"]] if "set-cookie" in res.headers else [])]
    for line in lines:
        name, _, value = line.split(";", 1)[0].partition("=")
        if value:
            jar[name] = value
        else:
            jar.pop(name, None)
    return "; ".join(f"{k}={v}" for k, v in jar.items())


class Studio:
    """Studio's page in a browser on this machine."""

    HEADERS = {"x-lyn-studio": "1", "origin": "http://localhost:8080", "sec-fetch-site": "same-origin"}

    def __init__(self, app: App) -> None:
        self.app = app
        self.cookie = ""

    def ask(self, method: str, action: str, body: Any = None, **headers: str) -> Response:
        sent = {**self.HEADERS, **headers}
        if self.cookie:
            sent.setdefault("cookie", self.cookie)
        res = call(self.app, method, f"/_lyn/studio/api/{action}", sent, body)
        self.cookie = cookies(res, self.cookie)
        return res

    def get(self, action: str) -> Any:
        return data(self.ask("GET", action))

    def post(self, action: str, body: Any = None) -> tuple[int, Any]:
        res = self.ask("POST", action, {} if body is None else body)
        return res.status, data(res)
