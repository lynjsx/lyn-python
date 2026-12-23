"""Lyn Studio's "UI Kit" tab: built-in components, the online component explorer, and bundle export/install.

A demo of a component from GitHub is somebody else's code: it runs in a process of its own, in the system's sandbox
(_demo_child.py), and not at all where there is none. Its page is served in two steps. A POST to `api/ui/demo`
(which needs Studio's custom header, so other sites cannot send it) renders the demo in a throwaway project and
keeps the HTML under a random one-time token. The iframe then loads `demo/<token>`, which only serves that stored HTML, with a CSP
`sandbox` that gives the demo an opaque origin: its scripts run, but cannot call Studio's API.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from typing import Any, Iterable, Iterator

from ..errors import CompileError, LynError
from ..http.request import Request
from ..http.response import Response
from ..runtime.browser_runtime import DIST_DIR, BrowserRuntime
from ._demo_child import NO_SANDBOX
from .kit import EXTENSION, UiError, UiKit
from .registry import DEFAULT_BRANCH, DEFAULT_REPO, LOCK_FILE, RemoteRegistry

DEMOS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "demos")
DEMO_TTL = 600
DEMO_SECONDS = 10
DEMO_MAX_BYTES = 2_000_000
MAX_DEMOS = 32

_demos: dict[str, tuple[str, float]] = {}
_demos_lock = threading.Lock()
_render_lock = threading.Lock()
_runs: dict[str, tuple[threading.Lock, int]] = {}
_runs_lock = threading.Lock()
_TOKEN_RE = re.compile(r"[0-9a-f]{32}\Z")
_SCRIPT_SRC_RE = re.compile(r'<script data-lyn-runtime src="[^"]*/([a-z]+)\.js(?:\?[^"]*)?"></script>')


def builtin_demo_source(name: str) -> str | None:
    path = os.path.join(DEMOS_DIR, UiKit.find(name)["name"] + EXTENSION)
    if not os.path.isfile(path):
        return None
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


def _demo_command(folder: str) -> list[str]:
    """What runs a demo of somebody else's in the system's sandbox; UiError where the system has none."""
    package = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    child = os.path.join(package, "ui", "_demo_child.py")
    sandbox = _mac_sandbox(folder)
    if not sandbox and not sys.platform.startswith("linux"):  # (Linux's own is set by the child, which says so if it can't)
        raise UiError(NO_SANDBOX)
    return [*sandbox, sys.executable, "-I", "-B", child, os.path.dirname(package), folder, DIST_DIR]


def _mac_sandbox(folder: str, platform: str = sys.platform, program: str = "/usr/bin/sandbox-exec") -> list[str]:
    """The start of the command that puts a demo in macOS's own sandbox; elsewhere nothing."""
    if platform != "darwin" or not os.access(program, os.X_OK):
        return []
    package = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    python = {os.path.realpath(p) for p in (sys.executable, os.path.join(sys.base_prefix, "Resources/Python.app/Contents/MacOS/Python"))}
    read = ["/System", "/usr", "/opt", "/Library/Apple", "/private/etc/localtime", "/private/var/db/timezone", "/dev", "/nix/store"]
    read += [os.path.realpath(p) for p in (sys.prefix, sys.base_prefix, sys.exec_prefix, package, DIST_DIR)]

    def each(kind: str, paths: Iterable[str]) -> str:
        return " ".join(f'({kind} "' + p.replace("\\", "\\\\").replace('"', '\\"') + '")' for p in sorted(set(paths)) if p != os.sep)

    return [program, "-p", f"""(version 1)
        (allow default)
        (deny network*)
        (deny process-fork)
        (deny process-exec*)
        (allow process-exec* {each("literal", python)})
        (deny file-write*)
        (allow file-write* (literal "/dev/null"))
        (deny file-read-data)
        (allow file-read-data (literal "/") {each("literal", [os.path.dirname(os.path.realpath(package))])} {each("subpath", [*read, folder])})
        (deny file-map-executable {each("subpath", [folder])})"""]


def _demo_env(folder: str) -> dict[str, str]:
    """The whole environment of a demo's process: nothing of the app's (its .env is in this one's)."""
    env = {"PATH": os.defpath, "HOME": folder, "TMPDIR": folder, "TEMP": folder, "TMP": folder, "LANG": "C.UTF-8", "TZ": "UTC"}
    if os.name == "nt" and "SYSTEMROOT" in os.environ:
        env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]  # Windows' Python doesn't start without it
    return env


def _kill_group(proc: subprocess.Popen[bytes]) -> None:
    """Ends the process and everything it started. (Before wait(): until then its number can't be another's.)"""
    try:
        if os.name == "nt":
            proc.kill()
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        pass


def _run_demo(folder: str) -> str:
    proc = subprocess.Popen(
        _demo_command(folder),
        cwd=folder,
        env=_demo_env(folder),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    got: list[bytes] = []

    def read() -> None:
        assert proc.stdout is not None
        got.append(proc.stdout.read(DEMO_MAX_BYTES + 1))

    reader = threading.Thread(target=read, daemon=True)
    try:
        reader.start()
        reader.join(DEMO_SECONDS)
        late = reader.is_alive()
    finally:
        _kill_group(proc)
        proc.wait()
        reader.join(1)
        if proc.stdout is not None and not reader.is_alive():
            proc.stdout.close()  # (it would wait for the reader, as long as something that left the group holds the pipe)
    if late:
        raise UiError(f"The demo took longer than {DEMO_SECONDS} seconds and was stopped")
    out = got[0] if got else b""
    if len(out) > DEMO_MAX_BYTES:
        raise UiError(f"The demo's page is bigger than {DEMO_MAX_BYTES // 1_000_000} MB")
    try:
        answer = json.loads(out)
    except ValueError:
        raise UiError("The demo's process ended without an answer") from None
    if not isinstance(answer, dict) or not isinstance(answer.get("html"), str):
        raise UiError(str(answer.get("error") if isinstance(answer, dict) else "The demo's process gave no page"))
    return answer["html"]


@contextmanager
def _one_run(key: str) -> Iterator[None]:
    """One run of a demo at a time: a second request for the same one waits for the first."""
    with _runs_lock:
        lock, waiting = _runs.get(key, (threading.Lock(), 0))
        _runs[key] = (lock, waiting + 1)
    try:
        if not lock.acquire(timeout=2 * DEMO_SECONDS):
            raise UiError("This demo is still running")
        try:
            yield
        finally:
            lock.release()
    finally:
        with _runs_lock:
            lock, waiting = _runs[key]
            if waiting > 1:
                _runs[key] = (lock, waiting - 1)
            else:
                del _runs[key]


def _write_demo(folder: str, name: str, component_source: str, demo_source: str, **settings: Any) -> None:
    """A project with the component and, at /demo, its demo: a page's component is named after its file."""
    files = {
        "lyn.json": json.dumps({"sources": ["ui"], "pages": "ui/pages", "navigation": "mpa", "studio": False, **settings}),
        os.path.join("ui", "components", name + EXTENSION): component_source,
        os.path.join("ui", "pages", "demo" + EXTENSION): demo_source,
    }
    for rel, text in files.items():
        path = os.path.join(folder, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)


def _framed(html: str) -> str:
    """The page for Studio's frame: with the runtime in it, as the frame's own origin can't load it."""

    def inline(m: re.Match[str]) -> str:
        js = BrowserRuntime.asset_content(m.group(1) + ".js") or ""
        return "<script data-lyn-runtime>" + js.replace("</script", "<\\/script") + "</script>"

    html = _SCRIPT_SRC_RE.sub(inline, html)
    html = re.sub(r'<meta name="csrf-token"[^>]*>\n?', "", html)
    return html.replace("<body>", '<body style="margin:0;padding:16px;background:#f8fafc;font-family:ui-sans-serif,system-ui,sans-serif">', 1)


def render_remote_demo(component_name: str, component_source: str, demo_source: str) -> str:
    """Renders `Demo()` of a component from GitHub: anybody's code, so it never runs in this process.

    It runs in one of its own (_demo_child.py), in the system's sandbox, without this one's environment, in a temporary
    folder, for at most DEMO_SECONDS. UiError where the system has no sandbox, or when the demo fails.
    """
    name = UiKit.sanitize_name(component_name)
    key = hashlib.sha256("\0".join((name, component_source, demo_source)).encode("utf-8", "replace")).hexdigest()
    with _one_run(key):
        tmp = os.path.realpath(tempfile.mkdtemp(prefix="lyn-ui-demo-"))
        try:
            _write_demo(tmp, name, component_source, demo_source, debug=True)  # (its error page says what went wrong)
            return _framed(_run_demo(tmp))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


def render_demo(component_name: str, component_source: str, demo_source: str) -> str:
    """Renders `Demo()` from demo_source, next to the component, as a complete HTML page with the runtime inline.

    In this process, so only for Lyn's own components: see render_remote_demo for others.
    """
    from ..http.app import App  # imported here: lyn.http imports Studio, which imports this module

    name = UiKit.sanitize_name(component_name)
    tmp = tempfile.mkdtemp(prefix="lyn-ui-demo-")
    try:
        _write_demo(tmp, name, component_source, demo_source)
        # Page state is per thread; one demo at a time keeps two renders from mixing theirs.
        with _render_lock:
            app = App.from_config(tmp)
            if "Demo" not in app.project.components:
                raise UiError("The demo file has no Demo() component")
            res = app.handle(Request.build(method="GET", path="/demo", headers={"host": "127.0.0.1"}))
        html = res.body_string
        if res.status != 200:
            raise UiError(f"The demo failed to render (HTTP {res.status}): {html[:300]}")
    finally:
        # The app put its root on the import path. Left there, whoever creates that folder again (in a shared /tmp)
        # would decide what this process imports next.
        while tmp in sys.path:
            sys.path.remove(tmp)
        shutil.rmtree(tmp, ignore_errors=True)

    return _framed(html)


def store_demo(html: str) -> str:
    token = secrets.token_hex(16)
    now = time.time()
    with _demos_lock:
        for key in [k for k, (_, at) in _demos.items() if now - at > DEMO_TTL]:
            _demos.pop(key, None)
        while len(_demos) >= MAX_DEMOS:
            _demos.pop(min(_demos, key=lambda k: _demos[k][1]), None)
        _demos[token] = (html, now)
    return token


def demo_response(token: str) -> Response:
    with _demos_lock:
        hit = _demos.get(token) if _TOKEN_RE.match(token) else None
    if hit is None or time.time() - hit[1] > DEMO_TTL:
        return Response.text("This demo has expired: open it again from Lyn Studio.", status=404)
    return Response.html(
        hit[0],
        headers={
            "cache-control": "no-store",
            # An opaque origin: the demo's scripts run, but are cross-origin to Studio and the app.
            "content-security-policy": "sandbox allow-scripts allow-forms; frame-ancestors 'self'",
            "x-frame-options": "SAMEORIGIN",
            "x-content-type-options": "nosniff",
            "referrer-policy": "no-referrer",
        },
    )


class UiStudioApi:
    """The `api/ui/*` endpoints. Studio has already checked the client, the Host and the X-Lyn-Studio header."""

    def __init__(self, project: Any) -> None:
        self._project = project

    def handle(self, req: Request, sub: str) -> Response | None:
        routes = {
            ("GET", "/api/ui/catalog"): self._catalog,
            ("GET", "/api/ui/source"): self._source,
            ("POST", "/api/ui/add"): self._add,
            ("POST", "/api/ui/export"): self._export,
            ("POST", "/api/ui/install"): self._install,
            ("GET", "/api/ui/remote"): self._remote,
            ("GET", "/api/ui/remote/preview"): self._remote_preview,
            ("POST", "/api/ui/remote/install"): self._remote_install,
            ("POST", "/api/ui/demo"): self._demo,
        }
        fn = routes.get((req.method, sub))
        if fn is None:
            return None
        try:
            return fn(req)
        except (UiError, CompileError) as exc:
            return Response.json({"ok": False, "error": str(exc)}, status=400)
        except LynError as exc:
            return Response.json({"ok": False, "error": str(exc)}, status=400)

    # --- helpers --------------------------------------------------------------------------------------------

    def _root(self) -> str:
        return self._project.config.root

    def _rel(self, path: str) -> str:
        return os.path.relpath(path, self._root()).replace(os.sep, "/")

    def _components_dir(self) -> str:
        return UiKit.components_dir(self._root())

    @staticmethod
    def _body(req: Request) -> dict[str, Any]:
        return req.json if isinstance(req.json, dict) else {}

    @staticmethod
    def _repo_branch(values: dict[str, Any]) -> tuple[str, str]:
        repo = str(values.get("repo") or "").strip() or DEFAULT_REPO
        branch = str(values.get("branch") or "").strip() or DEFAULT_BRANCH
        return repo, branch

    def _project_files(self) -> list[str]:
        root = os.path.realpath(self._root())
        files = []
        for f in self._project.compiled_files.keys():
            real = os.path.realpath(f)
            if real.startswith(root + os.sep):
                files.append(os.path.relpath(real, root).replace(os.sep, "/"))
        return sorted(files)

    # --- endpoints ------------------------------------------------------------------------------------------

    def _catalog(self, req: Request) -> Response:
        try:
            comp_dir = self._components_dir()
        except UiError:
            comp_dir = None
        catalog = []
        for item in UiKit.catalog().values():
            catalog.append(
                {
                    **{k: v for k, v in item.items() if k != "file"},
                    "installed": bool(comp_dir and os.path.isfile(os.path.join(comp_dir, item["name"] + EXTENSION))),
                    "hasDemo": os.path.isfile(os.path.join(DEMOS_DIR, item["name"] + EXTENSION)),
                }
            )
        lock_path = os.path.join(RemoteRegistry.project_root(self._root()), LOCK_FILE)
        lock: dict[str, Any] = {"file": self._rel(lock_path), "exists": os.path.isfile(lock_path), "problems": {}}
        if lock["exists"]:
            try:
                lock["entries"] = len(RemoteRegistry._read_lock(lock_path)["components"])
                lock["problems"] = RemoteRegistry.verify_lock(lock_path)
            except UiError as exc:
                lock["error"] = str(exc)
        return Response.json(
            {
                "catalog": catalog,
                "componentsDir": self._rel(comp_dir) if comp_dir else None,
                "files": self._project_files(),
                "defaultRepo": DEFAULT_REPO,
                "defaultBranch": DEFAULT_BRANCH,
                "lock": lock,
            }
        )

    def _source(self, req: Request) -> Response:
        name = UiKit.find(str(req.query.get("name", "")))["name"]
        return Response.json({"ok": True, "name": name, "source": UiKit.source(name), "demo": builtin_demo_source(name)})

    def _add(self, req: Request) -> Response:
        data = self._body(req)
        path = UiKit.add(str(data.get("name", "")), self._components_dir(), overwrite=bool(data.get("force")))
        self._project.refresh()
        return Response.json({"ok": True, "path": self._rel(path)})

    def _export(self, req: Request) -> Response:
        data = self._body(req)
        rel = str(data.get("file", "")).strip().lstrip("/\\")
        if rel not in self._project_files():
            return Response.json({"ok": False, "error": "Only .lynpy files in this project's sources can be exported"}, status=404)
        meta = {k: str(data[k]).strip() for k in ("name", "version", "author", "description") if str(data.get(k) or "").strip()}
        tags = data.get("tags")
        if isinstance(tags, str) and tags.strip():
            meta["tags"] = [t.strip() for t in tags.split(",") if t.strip()]  # type: ignore[assignment]
        bundle = UiKit.export(os.path.join(self._root(), rel), None, meta)
        return Response.json({"ok": True, "bundle": bundle})

    def _install(self, req: Request) -> Response:
        data = self._body(req)
        raw = data.get("bundle")
        if not isinstance(raw, str) or not raw.strip():
            return Response.json({"ok": False, "error": "Paste a .lyn-ui.json bundle to install"}, status=400)
        if os.path.exists(raw.strip()):
            # The CLI accepts a path; Studio takes only the JSON, never a file on this machine.
            return Response.json({"ok": False, "error": "Paste the bundle's JSON, not a path"}, status=400)
        path = UiKit.install(raw, self._components_dir(), overwrite=bool(data.get("force")))
        self._project.refresh()
        return Response.json({"ok": True, "path": self._rel(path)})

    def _remote(self, req: Request) -> Response:
        repo, branch = self._repo_branch(req.query)
        data = RemoteRegistry.list(repo, branch, self._project.config.cache_path, req.query.get("refresh") == "1")
        try:
            comp_dir: str | None = self._components_dir()
        except UiError:
            comp_dir = None
        for item in data["items"]:
            item["installed"] = bool(comp_dir and os.path.isfile(os.path.join(comp_dir, UiKit.sanitize_name(item["name"]) + EXTENSION)))
        data["componentsDir"] = self._rel(comp_dir) if comp_dir else None
        return Response.json(data)

    def _remote_preview(self, req: Request) -> Response:
        file = str(req.query.get("file", "")).strip()
        if not file:
            return Response.json({"ok": False, "error": "The file parameter is required"}, status=400)
        repo, branch = self._repo_branch(req.query)
        return Response.json(RemoteRegistry.preview(file, repo, branch))

    def _remote_install(self, req: Request) -> Response:
        data = self._body(req)
        file = str(data.get("file", "")).strip()
        if not file:
            return Response.json({"ok": False, "error": "The component file is required"}, status=400)
        repo, branch = self._repo_branch(data)
        commit = data.get("commit")
        # Install the commit the user looked at, not wherever the branch points by now
        commit = commit if isinstance(commit, str) and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit) else None
        res = RemoteRegistry.install(file, self._components_dir(), repo, branch, overwrite=bool(data.get("force")), commit=commit)
        self._project.refresh()
        return Response.json({"ok": True, "path": self._rel(res["path"]), "commit": res["commit"], "sha256": res["sha256"], "lockFile": self._rel(res["lockFile"])})

    def _demo(self, req: Request) -> Response:
        data = self._body(req)
        if data.get("kind") == "builtin":
            name = UiKit.find(str(data.get("name", "")))["name"]
            demo = builtin_demo_source(name)
            if demo is None:
                return Response.json({"ok": False, "error": f"{name} has no demo"}, status=404)
            html = render_demo(name, UiKit.source(name), demo)
        else:
            repo, branch = self._repo_branch(data)
            file = str(data.get("file", "")).strip()
            demo_file = str(data.get("demo", "")).strip()
            if not file or not demo_file:
                return Response.json({"ok": False, "error": "Both file and demo are required"}, status=400)
            commit = RemoteRegistry.resolve_commit(repo, branch)
            if commit is None:
                return Response.json({"ok": False, "error": f"{repo} has no branch or commit '{branch}'"}, status=404)
            comp = RemoteRegistry.preview(file, repo, commit)
            demo = RemoteRegistry.preview(demo_file, repo, commit)
            html = render_remote_demo(RemoteRegistry._base_name(file), comp["source"], demo["source"])
        base = self._project.config.studio_path.rstrip("/")
        return Response.json({"ok": True, "url": f"{base}/demo/{store_demo(html)}"})


UI_CSS = r"""
  .md h1,.md h2,.md h3{border:none;padding:0;margin:14px 0 8px;font-size:16px;display:block}
  .md p{margin:0 0 10px}.md ul{margin:0 0 10px 18px;padding:0}.md table{margin:8px 0 12px}
  .md blockquote{margin:0 0 10px;padding:6px 12px;border-left:3px solid var(--accent);color:var(--muted)}
  .hl-k{color:#c678dd}.hl-s{color:#98c379}.hl-c{color:#7f848e;font-style:italic}.hl-n{color:#d19a66}.hl-t{color:#e06c75}.hl-f{color:#61afef}.hl-a{color:#e5c07b}
  :root[data-theme="light"] .hl-k{color:#a626a4}:root[data-theme="light"] .hl-s{color:#50a14f}:root[data-theme="light"] .hl-n{color:#986801}:root[data-theme="light"] .hl-t{color:#e45649}:root[data-theme="light"] .hl-f{color:#4078f2}:root[data-theme="light"] .hl-a{color:#c18401}
  .ui-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(340px,1fr));gap:14px}
  .msg-ok{border-left:3px solid var(--ok-text)}.msg-ok .pad{color:var(--ok-text)}
  .msg-err{border-left:3px solid var(--err-text)}.msg-err .pad{color:var(--err-text)}
  .demo-frame{width:100%;height:480px;border:1px solid var(--border);border-radius:6px;background:#f8fafc;display:block}
"""

UI_JS = r"""
const uiCache = {};
const msgBox = (ok, html) => `<div class="card ${ok ? 'msg-ok' : 'msg-err'}"><div class="pad">${html}</div></div>`;
async function apiPost(path, body) {
  return api(path, { method: 'POST', body: JSON.stringify(body) });
}

async function renderUi(sub) {
  activeSub = sub;
  const d = await api('ui/catalog');
  uiCache.catalog = d;
  const lockBad = Object.keys((d.lock && d.lock.problems) || {}).length;
  setSidebar(`
    <div class="side-group">UI Library</div>
    <button class="nav ${sub==='catalog'?'active':''}" onclick="renderUi('catalog')"><span>Built-in UI Kit</span><span class="nav-count">${(d.catalog||[]).length}</span></button>
    <button class="nav ${sub==='remote'?'active':''}" onclick="renderUi('remote')"><span>Online Explorer</span><span class="nav-count">GH</span></button>
    <div class="side-group">Share</div>
    <button class="nav ${sub==='export'?'active':''}" onclick="renderUi('export')"><span>Export Bundle</span></button>
    <button class="nav ${sub==='install'?'active':''}" onclick="renderUi('install')"><span>Install Bundle</span></button>
    <div class="side-group">Installed</div>
    <button class="nav ${sub==='lock'?'active':''}" onclick="renderUi('lock')"><span>Lock File</span><span class="nav-count">${lockBad ? lockBad + ' !' : (d.lock && d.lock.entries) || 0}</span></button>
    <div class="pad muted" style="font-size:11px;margin-top:8px">Installs into <code>${esc(d.componentsDir || '—')}</code></div>
  `);
  if (sub === 'remote') return renderRemote();
  if (sub === 'export') return renderExport(d);
  if (sub === 'install') return renderInstall(d);
  if (sub === 'lock') return renderLock(d);
  const cards = (d.catalog || []).map(c => `
    <div class="card" style="margin-bottom:0;display:flex;flex-direction:column"><div class="pad" style="display:flex;flex-direction:column;gap:8px;flex:1">
      <div class="row" style="gap:8px">
        <strong style="font-size:15px">${esc(c.name)}</strong>
        <span class="badge b-post">v${esc(c.version)}</span>
        <span class="badge" style="background:var(--panel2);color:var(--muted)">${esc(c.category)}</span>
        ${c.installed ? '<span class="badge b-get">Installed</span>' : ''}
      </div>
      <div class="muted" style="font-size:13px">${esc(c.description)}</div>
      <div>${(c.tags||[]).map(t => `<span class="badge b-attr">${esc(t)}</span>`).join('')}</div>
      <div class="row" style="margin-top:auto;padding-top:8px;border-top:1px solid var(--border);justify-content:space-between">
        <div class="row" style="gap:6px">
          <button class="btn sec" data-name="${esc(c.name)}" onclick="inspectBuiltin(this.dataset.name,'source')">Source</button>
          ${c.hasDemo ? `<button class="btn sec" data-name="${esc(c.name)}" onclick="inspectBuiltin(this.dataset.name,'demo')">Demo</button>` : ''}
        </div>
        <button class="btn ${c.installed ? 'sec' : ''}" data-name="${esc(c.name)}" data-force="${c.installed ? '1' : '0'}" onclick="addUiComponent(this.dataset.name, this.dataset.force==='1')">${c.installed ? 'Reinstall' : '+ Add to Project'}</button>
      </div>
    </div></div>`).join('');
  setMain(`
    <h1>Built-in UI Kit <span class="muted" style="font-size:13px;font-weight:400">Same components as Lyn PHP · installs into <code>${esc(d.componentsDir || '—')}</code></span></h1>
    <div id="ui-msg"></div><div id="ui-preview"></div>
    <div class="ui-grid">${cards}</div>`);
}
window.renderUi = renderUi;

window.addUiComponent = async (name, force) => {
  const res = await apiPost('ui/add', { name, force });
  await renderUi('catalog');
  document.getElementById('ui-msg').innerHTML = res.ok
    ? msgBox(true, `Added <code>${esc(res.path)}</code>. Use it in any page: <code>&lt;${esc(name)} ... /&gt;</code>`)
    : msgBox(false, esc(res.error));
};

window.inspectBuiltin = async (name, section) => {
  const box = document.getElementById('ui-preview');
  box.innerHTML = '<div class="card"><div class="pad muted">Loading…</div></div>';
  const res = await api('ui/source?name=' + encodeURIComponent(name));
  if (!res.ok) { box.innerHTML = msgBox(false, esc(res.error)); return; }
  let content;
  if (section === 'demo') {
    const demo = await apiPost('ui/demo', { kind: 'builtin', name });
    content = demo.ok
      ? demoFrame(demo.url, name) + `<details style="margin-top:12px"><summary class="muted" style="cursor:pointer;font-size:12px">Demo source</summary><pre style="margin-top:8px"><code>${highlightCode(res.demo || '')}</code></pre></details>`
      : msgBox(false, esc(demo.error));
  } else {
    content = `<pre style="max-height:520px"><code>${highlightCode(res.source)}</code></pre>`;
  }
  const tabs = [['source','Source'],['demo','Demo']].map(([k,l]) => `<button class="btn ${k===section?'':'sec'}" data-name="${esc(name)}" data-sec="${k}" onclick="inspectBuiltin(this.dataset.name,this.dataset.sec)">${l}</button>`).join('');
  box.innerHTML = `<div class="card"><div class="card-head"><span>${esc(name)}</span><div class="row">${tabs}<button class="btn sec" onclick="document.getElementById('ui-preview').innerHTML=''">Close</button></div></div><div class="pad">${content}</div></div>`;
};

function demoFrame(url, name) {
  return `<iframe class="demo-frame" src="${esc(url)}" title="${esc(name)} demo" sandbox="allow-scripts allow-forms"></iframe>`;
}

function renderRemote() {
  const repo = uiCache.remoteRepo || uiCache.catalog.defaultRepo;
  const branch = uiCache.remoteBranch || uiCache.catalog.defaultBranch;
  uiCache.remCategory = ''; uiCache.remTag = '';
  setMain(`
    <h1>Online Component Explorer <a href="https://github.com/${esc(repo)}" target="_blank" rel="noopener" class="badge b-attr" style="font-weight:500">${esc(repo)} ↗</a></h1>
    <div class="card"><div class="pad">
      <div class="row" style="margin-bottom:10px">
        <input id="rem-repo" value="${esc(repo)}" placeholder="owner/repo" style="width:240px">
        <input id="rem-branch" value="${esc(branch)}" placeholder="main" style="width:90px">
        <button class="btn" onclick="loadRemoteCatalog(false)">Load</button>
        <select id="rem-cat" onchange="uiCache.remCategory=this.value;renderRemoteList()" style="min-width:150px"><option value="">All Categories</option></select>
        <input id="rem-search" placeholder="Search name, description, tags..." oninput="renderRemoteList()" style="flex:1;min-width:180px">
        <button class="btn sec" onclick="loadRemoteCatalog(true)">Refresh</button>
      </div>
      <div id="rem-tags" class="row" style="gap:6px"></div>
    </div></div>
    <div id="rem-msg"></div><div id="rem-preview"></div>
    <div id="rem-list"><div class="card"><div class="pad muted">Loading components from <code>${esc(repo)}</code>…</div></div></div>`);
  loadRemoteCatalog(false);
}

window.loadRemoteCatalog = async (refresh) => {
  const repo = (document.getElementById('rem-repo')?.value || uiCache.catalog.defaultRepo).trim();
  const branch = (document.getElementById('rem-branch')?.value || uiCache.catalog.defaultBranch).trim();
  uiCache.remoteRepo = repo; uiCache.remoteBranch = branch;
  const box = document.getElementById('rem-list');
  try {
    const res = await api(`ui/remote?repo=${encodeURIComponent(repo)}&branch=${encodeURIComponent(branch)}&refresh=${refresh ? '1' : '0'}`);
    if (res.ok === false || res.error) { box.innerHTML = msgBox(false, esc(res.error)); return; }
    uiCache.remoteData = res;
    renderRemoteList();
  } catch (e) {
    box.innerHTML = msgBox(false, esc(e.message));
  }
};

window.renderRemoteList = () => {
  const box = document.getElementById('rem-list');
  const d = uiCache.remoteData;
  if (!box || !d) return;
  const catSel = document.getElementById('rem-cat');
  if (catSel) catSel.innerHTML = '<option value="">All Categories</option>' + (d.categories||[]).map(c => `<option value="${esc(c)}" ${c===uiCache.remCategory?'selected':''}>${esc(c)}</option>`).join('');
  const tagsEl = document.getElementById('rem-tags');
  if (tagsEl) {
    const active = uiCache.remTag || '';
    tagsEl.innerHTML = (d.tags||[]).length
      ? '<span class="muted" style="font-size:12px">Tags:</span>' + (d.tags||[]).map(t => `<button class="btn ${t===active?'':'sec'}" style="padding:3px 8px;font-size:11px" data-tag="${esc(t)}" onclick="uiCache.remTag=(uiCache.remTag===this.dataset.tag?'':this.dataset.tag);renderRemoteList()">#${esc(t)}</button>`).join('')
      : '';
  }
  const q = (document.getElementById('rem-search')?.value || '').trim().toLowerCase();
  const cat = uiCache.remCategory || '', tag = (uiCache.remTag || '').toLowerCase();
  const items = (d.items||[]).filter(it => {
    if (cat && it.category !== cat) return false;
    if (tag && !(it.tags||[]).map(x => String(x).toLowerCase()).includes(tag)) return false;
    return !q || [it.name, it.description, it.category, ...(it.tags||[])].join(' ').toLowerCase().includes(q);
  });
  if (d.empty || !items.length) {
    box.innerHTML = `<div class="card"><div class="pad"><strong>${d.empty ? `No components published in ${esc(d.repo)} yet.` : 'No components match your filter.'}</strong>
      <div class="muted" style="font-size:13px;margin:8px 0">Put each component in <code>components/&lt;Category&gt;/&lt;Name&gt;/</code> with <code>component/&lt;Name&gt;.lynpy</code>, <code>demo/Demo.lynpy</code>, <code>docs/README.md</code>, <code>faq/FAQ.md</code> and <code>preview/preview.svg</code>, list it in a root <code>registry.json</code>, push, and click <strong>Refresh</strong>.</div></div></div>`;
    return;
  }
  const commit = d.commit ? ` · commit <code>${esc(String(d.commit).slice(0, 12))}</code>` : '';
  box.innerHTML = `<div class="muted" style="font-size:12px;margin-bottom:8px">${items.length} component(s) from <code>${esc(d.repo)}@${esc(d.branch)}</code>${commit}${d.cached ? ' (cached)' : ''}</div><div class="ui-grid">` + items.map(c => {
    const idx = (d.items||[]).indexOf(c);
    const img = c.imageUrl ? `<div style="background:var(--code-bg);border-bottom:1px solid var(--border);aspect-ratio:16/9;overflow:hidden;cursor:pointer" data-idx="${idx}" onclick="inspectRemote(+this.dataset.idx,'file')"><img src="${esc(c.imageUrl)}" alt="${esc(c.name)} preview" loading="lazy" style="width:100%;height:100%;object-fit:cover;display:block"></div>` : '';
    const by = c.author ? (c.website ? `<a href="${esc(c.website)}" target="_blank" rel="noopener noreferrer">${esc(c.author)}</a>` : esc(c.author)) : '';
    const meta = (by || c.contributedAt) ? `<div class="muted" style="font-size:11px">${by ? 'By ' + by : ''}${by && c.contributedAt ? ' · ' : ''}${esc(c.contributedAt || '')}</div>` : '';
    return `<div class="card" style="margin-bottom:0;display:flex;flex-direction:column">${img}
      <div class="pad" style="display:flex;flex-direction:column;gap:8px;flex:1">
        <div class="row" style="gap:8px"><strong style="font-size:15px">${esc(c.name)}</strong><span class="badge b-post">v${esc(c.version)}</span>
          <button class="badge" style="background:var(--panel2);color:var(--muted);border:none;cursor:pointer" data-cat="${esc(c.category)}" onclick="uiCache.remCategory=this.dataset.cat;renderRemoteList()">${esc(c.category)}</button>
          ${c.installed ? '<span class="badge b-get">Installed</span>' : ''}</div>
        ${meta}
        <div class="muted" style="font-size:13px">${esc(c.description)}</div>
        <div>${(c.tags||[]).map(t => `<button class="badge b-attr" style="border:none;cursor:pointer" data-tag="${esc(t)}" onclick="uiCache.remTag=this.dataset.tag;renderRemoteList()">#${esc(t)}</button>`).join('')}</div>
        <div class="row" style="margin-top:auto;padding-top:8px;border-top:1px solid var(--border);justify-content:space-between">
          <div class="row" style="gap:6px">
            <button class="btn sec" data-idx="${idx}" onclick="inspectRemote(+this.dataset.idx,'file')">Source</button>
            ${c.demo ? `<button class="btn sec" data-idx="${idx}" onclick="inspectRemote(+this.dataset.idx,'demo')">Demo</button>` : ''}
            ${c.docs ? `<button class="btn sec" data-idx="${idx}" onclick="inspectRemote(+this.dataset.idx,'docs')">Docs</button>` : ''}
            ${c.faq ? `<button class="btn sec" data-idx="${idx}" onclick="inspectRemote(+this.dataset.idx,'faq')">FAQ</button>` : ''}
          </div>
          <button class="btn ${c.installed ? 'sec' : ''}" data-idx="${idx}" onclick="installRemote(+this.dataset.idx)">${c.installed ? 'Reinstall' : '+ Install'}</button>
        </div>
      </div></div>`;
  }).join('') + '</div>';
};

window.inspectRemote = async (idx, section) => {
  const d = uiCache.remoteData;
  const item = (d?.items || [])[idx];
  if (!item) return;
  const repo = uiCache.remoteRepo;
  // The commit the listing was read at, so the preview shows what the list showed
  const ref = d.commit || uiCache.remoteBranch;
  const target = item[section] || item.file;
  const box = document.getElementById('rem-preview');
  box.innerHTML = `<div class="card"><div class="pad muted">Fetching ${esc(target)}…</div></div>`;
  const res = await api(`ui/remote/preview?file=${encodeURIComponent(target)}&repo=${encodeURIComponent(repo)}&branch=${encodeURIComponent(ref)}`);
  if (res.ok === false || res.error) { box.innerHTML = msgBox(false, esc(res.error)); return; }
  let content;
  if (section === 'demo') {
    content = `<div class="muted" style="font-size:12px;margin-bottom:8px">The demo runs <code>${esc(item.file)}</code> and <code>${esc(item.demo)}</code> on this machine, in a throwaway project. Run it only for code you trust.</div>
      <div id="rem-demo"><button class="btn" data-idx="${idx}" onclick="runRemoteDemo(+this.dataset.idx)">Run demo</button></div>
      <details style="margin-top:12px" open><summary class="muted" style="cursor:pointer;font-size:12px">Demo source</summary><pre style="margin-top:8px"><code>${highlightCode(res.source)}</code></pre></details>`;
  } else if (res.kind === 'markdown') {
    content = renderMarkdown(res.source);
  } else {
    content = `<pre style="max-height:520px"><code>${highlightCode(res.source)}</code></pre>`;
  }
  const tabs = [['file','Component'], ...(item.demo ? [['demo','Demo']] : []), ...(item.docs ? [['docs','Docs']] : []), ...(item.faq ? [['faq','FAQ']] : [])]
    .map(([k,l]) => `<button class="btn ${k===section?'':'sec'}" data-idx="${idx}" data-sec="${k}" onclick="inspectRemote(+this.dataset.idx,this.dataset.sec)">${l}</button>`).join('');
  box.innerHTML = `<div class="card"><div class="card-head"><span>${esc(item.name)} — <code>${esc(res.file)}</code> <span class="muted">@ ${esc(String(res.commit).slice(0, 12))}</span></span><div class="row">${tabs}<button class="btn sec" onclick="document.getElementById('rem-preview').innerHTML=''">Close</button></div></div><div class="pad">${content}</div></div>`;
};

window.runRemoteDemo = async (idx) => {
  const d = uiCache.remoteData, item = d.items[idx];
  const box = document.getElementById('rem-demo');
  box.innerHTML = '<div class="muted">Rendering demo…</div>';
  const res = await apiPost('ui/demo', { kind: 'remote', repo: uiCache.remoteRepo, branch: d.commit || uiCache.remoteBranch, file: item.file, demo: item.demo });
  box.innerHTML = res.ok ? demoFrame(res.url, item.name) : msgBox(false, esc(res.error));
};

window.installRemote = async (idx) => {
  const d = uiCache.remoteData, item = d.items[idx];
  const res = await apiPost('ui/remote/install', { file: item.file, repo: uiCache.remoteRepo, branch: uiCache.remoteBranch, commit: d.commit || null, force: !!item.installed });
  const msg = document.getElementById('rem-msg');
  msg.innerHTML = res.ok
    ? msgBox(true, `Installed <code>${esc(res.path)}</code> at commit <code>${esc(String(res.commit).slice(0, 12))}</code>, recorded in <code>${esc(res.lockFile)}</code>`)
    : msgBox(false, esc(res.error));
  if (res.ok) loadRemoteCatalog(false);
};

function renderExport(d) {
  const opts = (d.files||[]).map(f => `<option value="${esc(f)}">${esc(f)}</option>`).join('');
  setMain(`
    <h1>Export Shareable UI Bundle (<code>.lyn-ui.json</code>)</h1>
    <div class="card"><div class="pad">
      <div class="row" style="margin-bottom:10px">
        <select id="exp-file" style="flex:1;min-width:240px">${opts}</select>
        <input id="exp-name" placeholder="Bundle name (optional)" style="width:180px">
        <input id="exp-ver" value="1.0.0" placeholder="Version" style="width:90px">
      </div>
      <div class="row" style="margin-bottom:12px">
        <input id="exp-author" placeholder="Author" style="width:180px">
        <input id="exp-tags" placeholder="tags, comma, separated" style="width:200px">
        <input id="exp-desc" placeholder="Short description" style="flex:1;min-width:200px">
        <button class="btn" onclick="exportBundle()">Export JSON</button>
      </div>
      <div class="row" style="margin-bottom:8px"><button class="btn sec" id="exp-copy" style="display:none" onclick="navigator.clipboard.writeText(document.getElementById('exp-out').textContent)">Copy</button><a class="btn sec" id="exp-dl" style="display:none">Download</a></div>
      <pre id="exp-out" class="muted">The lyn-ui/v1 bundle appears here.</pre>
    </div></div>`);
}

window.exportBundle = async () => {
  const v = id => document.getElementById(id).value;
  const res = await apiPost('ui/export', { file: v('exp-file'), name: v('exp-name'), version: v('exp-ver'), author: v('exp-author'), description: v('exp-desc'), tags: v('exp-tags') });
  const out = document.getElementById('exp-out');
  if (!res.ok) { out.textContent = res.error; return; }
  const json = JSON.stringify(res.bundle, null, 4);
  out.textContent = json;
  out.classList.remove('muted');
  const dl = document.getElementById('exp-dl');
  dl.href = URL.createObjectURL(new Blob([json + '\n'], { type: 'application/json' }));
  dl.download = res.bundle.name + '.lyn-ui.json';
  dl.style.display = ''; document.getElementById('exp-copy').style.display = '';
};

function renderInstall(d) {
  setMain(`
    <h1>Install Shared UI Bundle (<code>.lyn-ui.json</code>)</h1>
    <div class="card"><div class="pad">
      <div class="muted" style="font-size:12px;margin-bottom:6px">Paste a <code>lyn-ui/v1</code> bundle made for lyn-python. It must compile before anything is written; bundles for Lyn PHP or Java are refused. Installed code runs in your app: install only bundles you trust.</div>
      <textarea id="inst-json" style="min-height:200px" placeholder='{"schema":"lyn-ui/v1","language":"python","name":"Badge","source":"def Badge(label: str): ..."}'></textarea>
      <div class="row" style="margin-top:10px"><label><input type="checkbox" id="inst-force"> Overwrite if it exists</label><button class="btn" onclick="installBundle()">Install Component</button></div>
      <div id="inst-out" style="margin-top:10px"></div>
    </div></div>`);
}

window.installBundle = async () => {
  const res = await apiPost('ui/install', { bundle: document.getElementById('inst-json').value, force: document.getElementById('inst-force').checked });
  document.getElementById('inst-out').innerHTML = res.ok ? msgBox(true, `Installed <code>${esc(res.path)}</code>`) : msgBox(false, esc(res.error));
};

function renderLock(d) {
  const l = d.lock || {};
  const probs = Object.entries(l.problems || {});
  setMain(`
    <h1>Installed From Online Registries</h1>
    <div class="card"><div class="pad">
      <div style="margin-bottom:8px">Lock file: <code>${esc(l.file)}</code> ${l.exists ? `<span class="badge b-post">${l.entries || 0} component(s)</span>` : '<span class="badge b-warn">not created yet</span>'}</div>
      <div class="muted" style="font-size:13px">Each install from the Online Explorer records the repository, commit, and the sha256 of the downloaded and installed file. Commit the lock file with your app.</div>
    </div></div>
    ${l.error ? msgBox(false, esc(l.error)) : ''}
    ${l.exists && !l.error ? (probs.length
      ? `<div class="card"><table><thead><tr><th>File</th><th>Problem</th></tr></thead><tbody>${probs.map(([f, p]) => `<tr><td><code>${esc(f)}</code></td><td><span class="badge b-err">${esc(p)}</span></td></tr>`).join('')}</tbody></table></div>`
      : msgBox(true, 'Every installed file matches its recorded sha256.')) : ''}`);
}

function renderMarkdown(md) {
  const inline = s => esc(s)
    .replace(/`([^`]+)`/g, '<code>$1</code>')
    .replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>')
    .replace(/\*([^*]+)\*/g, '<em>$1</em>')
    .replace(/\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');
  const lines = String(md || '').replace(/\r\n/g, '\n').split('\n');
  let html = '', i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (line.trim().startsWith('```')) {
      const code = []; i++;
      while (i < lines.length && !lines[i].trim().startsWith('```')) code.push(lines[i++]);
      i++;
      html += `<pre><code>${highlightCode(code.join('\n'))}</code></pre>`;
      continue;
    }
    if (/^\|.+\|$/.test(line.trim()) && i + 1 < lines.length && /^\|[\s:|-]+\|$/.test(lines[i + 1].trim())) {
      const row = r => r.trim().slice(1, -1).split('|').map(c => c.trim());
      const head = row(line); i += 2;
      const body = [];
      while (i < lines.length && /^\|.+\|$/.test(lines[i].trim())) body.push(row(lines[i++]));
      html += '<table><thead><tr>' + head.map(h => `<th>${inline(h)}</th>`).join('') + '</tr></thead><tbody>' + body.map(r => '<tr>' + r.map(c => `<td>${inline(c)}</td>`).join('') + '</tr>').join('') + '</tbody></table>';
      continue;
    }
    const h = line.match(/^(#{1,3})\s+(.+)$/);
    if (h) { html += `<h${h[1].length}>${inline(h[2])}</h${h[1].length}>`; i++; continue; }
    if (/^\s*[-*]\s+/.test(line)) {
      const items = [];
      while (i < lines.length && /^\s*[-*]\s+/.test(lines[i])) items.push(lines[i++].replace(/^\s*[-*]\s+/, ''));
      html += '<ul>' + items.map(it => `<li>${inline(it)}</li>`).join('') + '</ul>';
      continue;
    }
    if (line.trim().startsWith('> ')) {
      const q = [];
      while (i < lines.length && lines[i].trim().startsWith('> ')) q.push(lines[i++].trim().slice(2));
      html += `<blockquote>${inline(q.join(' '))}</blockquote>`;
      continue;
    }
    if (line.trim() === '') { i++; continue; }
    const para = [];
    while (i < lines.length && lines[i].trim() !== '' && !/^(#{1,3}\s|```|\||> |\s*[-*]\s)/.test(lines[i].trim())) para.push(lines[i++]);
    html += `<p>${inline(para.join(' '))}</p>`;
  }
  return `<div class="md">${html}</div>`;
}

function highlightCode(code) {
  const s = String(code ?? '');
  const re = /(#[^\n]*)|("{3}[\s\S]*?"{3}|'(?:\\.|[^'\\\n])*'|"(?:\\.|[^"\\\n])*")|(@[A-Za-z_][A-Za-z0-9_.]*)|(<\/?[A-Za-z][A-Za-z0-9_.:-]*|\/?>)|\b(def|return|lambda|if|elif|else|for|in|not|and|or|is|while|try|except|finally|raise|with|as|import|from|class|pass|break|continue|None|True|False|state|live|call|context)\b|\b(\d+(?:\.\d+)?)\b|\b([A-Za-z_][A-Za-z0-9_]*)(?=\s*\()/g;
  let out = '', last = 0, m;
  while ((m = re.exec(s)) !== null) {
    if (m.index > last) out += esc(s.slice(last, m.index));
    const cls = m[1] ? 'hl-c' : m[2] ? 'hl-s' : m[3] ? 'hl-a' : m[4] ? 'hl-t' : m[5] ? 'hl-k' : m[6] ? 'hl-n' : 'hl-f';
    out += `<span class="${cls}">${esc(m[0])}</span>`;
    last = re.lastIndex;
  }
  if (last < s.length) out += esc(s.slice(last));
  return out;
}
"""
