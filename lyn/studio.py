"""Built-in Developer Management UI at `/_lyn/studio` (auto-enabled in dev / `lynpy serve`).

Shares the unified Lyn Studio layout: topbar, collapsible left sidebar, dark/light theme,
Overview + Environment (secrets with their middle hidden), Routes & RPC Playground, the component graph (Components), Live Hub Monitor, Jobs & Queue,
live Request Profiler, `lynpy check` Compiler Diagnostics, and the UI Kit (built-in components,
Online Explorer, bundle export/install).
"""

from __future__ import annotations

import ipaddress
import json
import os
import platform
import re
import threading
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .env import Env
from .http.request import Request
from .http.response import Response
from .queue import Queue
from .runtime.live_hub import LiveHub
from .studio_database import DATABASE_JS, database_payload, migrate_response, table_response
from .ui.studio import UI_CSS, UI_JS, UiStudioApi, demo_response
from .version import VERSION

SECRET_ENV_RE = re.compile(
    r"(?:SECRET|TOKEN|PASS|PWD|KEY|CREDENTIAL|AUTH|PRIVATE|DSN|URL|URI|SALT|SIGNATURE|CERT|COOKIE|SESSION)",
    re.IGNORECASE,
)
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
# Headers a reverse proxy adds: Studio is never served through one, even one on this machine.
PROXY_HEADERS = ("forwarded", "x-forwarded-for", "x-forwarded-host", "x-real-ip")
# The component graph view: one file every Lyn port carries, byte for byte
GRAPH_JS = (Path(__file__).parent / "studio-graph.js").read_text(encoding="utf-8")
ENV_PREFIXES = ("LYN_", "PYTHON", "FLASK_", "DJANGO_", "FASTAPI_", "UVICORN_", "PORT", "HOST")


class RequestProfiler:
    MAX_ENTRIES = 100

    def __init__(self) -> None:
        self._entries: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def record(self, *, method: str, path: str, status: int, duration_ms: float) -> None:
        with self._lock:
            self._entries.insert(
                0,
                {
                    "time": datetime.now().strftime("%H:%M:%S"),
                    "method": str(method),
                    "path": str(path),
                    "status": int(status),
                    "durationMs": round(float(duration_ms), 2),
                },
            )
            while len(self._entries) > self.MAX_ENTRIES:
                self._entries.pop()

    def entries(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._entries)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


# Studio's Environment view script: a secret arrives with its middle hidden; its full value is fetched only for
# Unmask or Copy (a secret set only in the process environment is never sent to the page, so it has neither).
ENV_JS = """
let envShown = [];
function envRowsFrom(env) {
  envShown = Array.isArray(env)
    ? env.map(e => ({ key: e.key, value: e.value, masked: !!e.masked, fromFile: !!e.fromFile, full: e.masked ? null : e.value, open: false }))
    : Object.entries(env || {}).map(([key, value]) => ({ key, value, masked: false, fromFile: false, full: value, open: false }));
  return envShown;
}
async function envFull(e) {
  if (e.full !== null) return e.full;
  const res = await api('env/reveal', { method: 'POST', body: JSON.stringify({ key: e.key }) });
  if (typeof res.value !== 'string') throw new Error(res.error || 'Could not read the value');
  e.full = res.value;
  return e.full;
}
window.toggleEnv = async (i) => {
  const e = envShown[i];
  const val = document.getElementById('env-val-' + i);
  const eye = document.getElementById('env-eye-' + i);
  if (!e || !val || !eye) return;
  try {
    e.open = !e.open;
    val.textContent = e.open ? await envFull(e) : e.value;
    eye.textContent = e.open ? 'Mask' : 'Unmask';
  } catch (err) {
    e.open = false;
    eye.textContent = 'Unmask';
    val.textContent = e.value + ' (' + err.message + ')';
  }
};
function copyText(text) {
  if (navigator.clipboard && window.isSecureContext) return navigator.clipboard.writeText(text);
  const area = document.createElement('textarea');
  area.value = text;
  area.setAttribute('readonly', '');
  area.style.position = 'fixed';
  area.style.opacity = '0';
  document.body.appendChild(area);
  area.select();
  const ok = document.execCommand('copy');
  area.remove();
  return ok ? Promise.resolve() : Promise.reject(new Error('Copy is blocked by the browser'));
}
window.copyEnv = async (i) => {
  const e = envShown[i];
  const btn = document.getElementById('env-copy-' + i);
  if (!e || !btn) return;
  try {
    await copyText(await envFull(e));
    btn.textContent = 'Copied';
  } catch (err) {
    btn.textContent = 'Copy failed';
    btn.title = err.message;
  }
  setTimeout(() => { btn.textContent = 'Copy'; }, 1500);
};
function envActions(e, i) {
  if (e.masked && !e.fromFile) return '<span class="muted" title="Set in the process environment, not a .env file">process env</span>';
  return (e.masked ? `<button class="btn sec sm" id="env-eye-${i}" onclick="toggleEnv(${i})">Unmask</button> ` : '')
    + `<button class="btn sec sm" id="env-copy-${i}" onclick="copyEnv(${i})">Copy</button>`;
}
function renderEnvTable(list) {
  const rows = list.map((e, i) => `<tr>
      <td><code>${esc(e.key)}</code></td>
      <td><code id="env-val-${i}" class="env-val">${esc(e.value)}</code></td>
      <td class="env-actions">${envActions(e, i)}</td></tr>`).join('')
    || '<tr><td colspan="3" class="muted">No .env values loaded with Env.load, and no matching environment variables set.</td></tr>';
  setMain(`<h1>Environment Variables (the middle of secrets is hidden) <button class="btn sec" onclick="renderOverview('env')">Refresh</button></h1>
    <div class="card"><div class="card-head"><span>.env files &amp; Runtime ENV</span><span>${list.length} entries</span></div>
    <table><thead><tr><th>Key</th><th>Value</th><th></th></tr></thead><tbody>${rows}</tbody></table></div>`);
}
"""


class Studio:
    def __init__(self, project: Any, profiler: RequestProfiler) -> None:
        self._project = project
        self._profiler = profiler
        self._ui = UiStudioApi(project)

    def allows(self, req: Request) -> bool:
        """Studio answers only this machine: a loopback client, a loopback (or listed) Host, and no proxy.

        The Host check stops DNS rebinding (a page on evil.example whose name now points at 127.0.0.1);
        the proxy check stops a reverse proxy on this machine from passing on requests from anywhere.
        """
        cfg = self._project.config
        try:
            ip = ipaddress.ip_address(str(req.remote_ip).split("%", 1)[0])
            mapped = getattr(ip, "ipv4_mapped", None)
            loopback = ip.is_loopback or bool(mapped is not None and mapped.is_loopback)
        except ValueError:
            loopback = False
        if not loopback:
            return False
        if any(req.header(h) for h in PROXY_HEADERS):
            return False
        host = req.header("host").strip().lower()
        if not host:
            return True
        if host.startswith("["):
            hostname = host[1 : host.find("]")] if "]" in host else host
        else:
            hostname = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
        allowed = LOOPBACK_HOSTS | {h.strip().lower() for h in cfg.studio_hosts}
        if not (hostname in allowed or hostname.endswith(".localhost")):
            return False
        # Another site's page (a cross-site Origin or Sec-Fetch-Site) never reaches Studio, even with a loopback Host.
        site = req.header("sec-fetch-site").strip().lower()
        if site and site not in ("same-origin", "none"):
            return False
        origin = req.header("origin").strip().lower()
        if origin:
            if origin == "null" or urlsplit(origin).netloc != host:
                return False
        return True

    def handle(self, req: Request) -> Response:
        if not self.allows(req):
            return Response.text("Not Found", status=404)
        base = self._project.config.studio_path.rstrip("/")
        sub = req.path[len(base) :] if req.path.startswith(base) else req.path
        if not sub:
            sub = "/"
        if sub.startswith("/api/"):
            # A custom header forces a CORS preflight, which other sites can't pass: no cross-site calls.
            if req.header("x-lyn-studio") != "1":
                return Response.json({"ok": False, "error": "Missing X-Lyn-Studio header"}, status=403)
            if req.method == "POST" and not req.is_json:
                return Response.json({"ok": False, "error": "Studio requires application/json"}, status=415)

        if req.method == "GET" and sub.startswith("/demo/"):
            # Serves only HTML a Studio POST rendered; the token is random and expires.
            return demo_response(sub[len("/demo/") :])
        if sub.startswith("/api/ui/"):
            res = self._ui.handle(req, sub)
            if res is not None:
                return res
        if req.method == "GET" and sub == "/":
            return Response.html(
                self._render_html(base),
                headers={
                    "cache-control": "no-store",
                    "x-frame-options": "DENY",
                    "content-security-policy": "frame-ancestors 'none'",
                    "referrer-policy": "no-referrer",
                },
            )
        if req.method == "GET" and sub == "/api/overview":
            return Response.json(self._overview_payload())
        if sub == "/api/env/reveal":
            # A secret's full value: a POST from Studio's own page only (the header and same-site checks above)
            if req.method != "POST":
                return Response.json({"ok": False, "error": "Use POST"}, status=405, headers={"allow": "POST"})
            return self._env_reveal(req)
        if req.method == "GET" and sub == "/api/routes":
            return Response.json(self._routes_payload())
        if req.method == "GET" and sub == "/api/graph":
            return Response.json(self._project.graph())
        if req.method == "GET" and sub == "/api/live":
            return Response.json(self._live_payload())
        if req.method == "POST" and sub == "/api/live/notify":
            data = req.json if isinstance(req.json, dict) else {}
            ch = str(data.get("channel", "")).strip()
            if not ch:
                return Response.json({"ok": False, "error": "Channel required"}, status=400)
            ev = LiveHub.notify(ch, data.get("payload"))
            return Response.json({"ok": True, "event": ev.to_dict()})
        if req.method == "GET" and sub == "/api/diagnostics":
            return Response.json(self._diagnostics_payload())
        if req.method == "GET" and sub == "/api/profiler":
            return Response.json({"entries": self._profiler.entries()})
        if req.method == "POST" and sub == "/api/profiler/clear":
            self._profiler.clear()
            return Response.json({"ok": True})
        if req.method == "GET" and sub == "/api/database":
            return Response.json(database_payload(self._project.config.root))
        if req.method == "GET" and sub == "/api/database/table":
            page = req.query.get("page", "1")
            return table_response(
                req.query.get("connection", ""), req.query.get("table", ""), int(page) if page.isascii() and page.isdigit() else 1
            )
        if req.method == "POST" and sub == "/api/database/migrate":
            return migrate_response(self._project.config.root)
        if req.method == "GET" and sub == "/api/queue":
            return Response.json(Queue.stats())
        return Response.json({"ok": False, "error": "Studio endpoint not found"}, status=404)

    def _redacted_env(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for k in sorted(os.environ.keys()):
            if not (k.startswith(ENV_PREFIXES) or k == "APP_ENV"):
                continue
            val = os.environ.get(k, "")
            out[k] = "•••••••• (redacted)" if SECRET_ENV_RE.search(k) else val
        return out

    def _env_rows(self) -> list[dict[str, Any]]:
        """Studio's Environment view: the LYN_ / PYTHON / ... process variables plus every value loaded from a .env
        file by Env.load. A secret arrives with its middle hidden (`sk_l••••••••3f9a`) and `masked` set; its full
        value is only sent when asked for, through env/reveal, and only for a value from a .env file."""
        rows: dict[str, str] = {}
        for k in sorted(os.environ.keys()):
            if k.startswith(ENV_PREFIXES) or k == "APP_ENV":
                rows[k] = os.environ.get(k, "")
        for k in Env.loaded_keys():
            rows[k] = Env.loaded(k) or ""
        out: list[dict[str, Any]] = []
        for k in sorted(rows):
            val = rows[k]
            secret = bool(SECRET_ENV_RE.search(k))
            shown = (Env.mask_middle(val) if val else "•••••••• (redacted)") if secret else val
            out.append({"key": k, "value": shown, "masked": secret, "fromFile": Env.loaded(k) is not None})
        return out

    def _env_reveal(self, req: Request) -> Response:
        data = req.json if isinstance(req.json, dict) else {}
        key = data.get("key")
        value = Env.loaded(key) if isinstance(key, str) and key else None
        if value is None:
            return Response.json({"ok": False, "error": "Unknown .env variable"}, status=404, headers={"cache-control": "no-store"})
        return Response.json({"key": key, "value": value}, headers={"cache-control": "no-store"})

    def _overview_payload(self) -> dict[str, Any]:
        comps = list(self._project.components.values())
        interactive = sum(1 for c in comps if c["def"].is_interactive)
        return {
            "framework": "lyn-python",
            "version": VERSION,
            "pythonVersion": platform.python_version(),
            "root": self._project.config.root,
            "navigation": self._project.config.navigation,
            "hotReload": self._project.config.hot_reload,
            "rpcPath": self._project.config.rpc_path,
            "livePath": self._project.config.live_path,
            "filesCount": len(self._project.compiled_files),
            "componentsCount": len(comps),
            "interactiveComponentsCount": interactive,
            "staticComponentsCount": len(comps) - interactive,
            "pagesCount": len(self._project.page_routes),
            "endpointsCount": len(self._project.endpoint_routes),
            "serverFunctionsCount": len(self._project.server_registry.names()),
            "liveChannelsCount": len(LiveHub.channel_patterns()),
            "liveCursor": LiveHub.cursor(),
            "env": self._env_rows(),
        }

    def _routes_payload(self) -> dict[str, Any]:
        rpcs: list[dict[str, Any]] = []
        for cf in self._project.compiled_files.values():
            for fn in cf.functions:
                if not fn.called_from_handlers:
                    continue
                rpcs.append(
                    {
                        "name": fn.name,
                        "file": self._rel_path(cf.file),
                        "line": fn.line,
                        "params": [{"name": p.name, "kind": p.kind, "default": p.default_code} for p in fn.params],
                        "auth": (fn.auth.ability or "authenticated") if fn.auth else None,
                        "rateLimit": f"{fn.rate_limit.max}/{fn.rate_limit.per}s" if fn.rate_limit else None,
                        "service": fn.service.name if fn.service else None,
                    }
                )
        return {
            "pages": [
                {
                    "pattern": r.pattern,
                    "component": r.comp_def.name,
                    "interactive": r.comp_def.is_interactive,
                    "file": self._rel_path(r.file),
                    "line": r.comp_def.line,
                }
                for r in self._project.page_routes
            ],
            "endpoints": [
                {
                    "methods": r.methods,
                    "pattern": r.pattern,
                    "fn": r.fn_def.name,
                    "auth": (r.fn_def.auth.ability or "authenticated") if r.fn_def.auth else None,
                    "file": self._rel_path(r.file),
                    "line": r.fn_def.line,
                }
                for r in self._project.endpoint_routes
            ],
            "rpcs": rpcs,
        }

    def _live_payload(self) -> dict[str, Any]:
        return {
            "cursor": LiveHub.cursor(),
            "channels": LiveHub.channel_patterns(),
            "events": LiveHub.recent_events(limit=50),
        }

    def _diagnostics_payload(self) -> dict[str, Any]:
        errors = self._project.check()
        files = [
            {
                "file": self._rel_path(cf.file),
                "jsBytes": len(cf.js_code.encode("utf-8")),
                "modules": cf.used_modules,
                "pyHelpers": cf.used_py,
                "components": [
                    {
                        "name": c.name,
                        "interactive": c.is_interactive,
                        "stateVars": [s.name for s in c.state_vars],
                        "liveVars": [l.name for l in c.live_vars],
                        "callCount": len(c.call_specs),
                        "line": c.line,
                    }
                    for c in cf.components
                ],
            }
            for cf in self._project.compiled_files.values()
        ]
        return {
            "ok": len(errors) == 0,
            "errors": [
                {"file": self._rel_path(e.file), "line": e.line, "col": e.col, "message": e.raw_message}
                for e in errors
            ],
            "files": files,
        }

    def _rel_path(self, file_path: str) -> str:
        root = self._project.config.root.rstrip(os.sep) + os.sep
        return file_path[len(root) :] if file_path.startswith(root) else file_path

    def _render_html(self, base: str) -> str:
        rpc_path = self._project.config.rpc_path
        py_ver = platform.python_version()
        base_js = json.dumps(base)
        rpc_js = json.dumps(rpc_path)
        return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Lyn Studio — Python Developer Management UI</title>
<script>(()=>{{try{{const t=localStorage.getItem('lyn_studio_theme')||(matchMedia('(prefers-color-scheme:light)').matches?'light':'dark');document.documentElement.dataset.theme=t;}}catch{{}}}})();</script>
<style>
  :root{{--bg:#262626;--panel:#303030;--panel2:#3a3a3a;--code-bg:#1c1c1c;--border:#444444;--border-hover:#5c6385;--th-bg:rgba(255,255,255,.04);--text:#e6e6e6;--muted:#a6a6a6;--accent:#8892bf;--accent-soft:rgba(136,146,191,.2);--btn-text:#ffffff;--link:#99a7e0;--ok-text:#6ee7b7;--warn-text:#fcd34d;--err-text:#fda4af;--info-text:#93c5fd;--teal-text:#c8cff0;--h1-border:#4f5b93;--tb-bg:#4f5b93;--tb-border:#353d66;--tb-active:#353d66;--tb-text:#eef0fa;--tb-pill-bg:rgba(0,0,0,.22);--tb-pill-border:rgba(255,255,255,.22);--side-bg:#222222;--side-border:#383838;--side-text:#cccccc;--side-muted:#8f8f8f;--side-hover:#2e2e2e;--side-active:#3d4775;--side-active-text:#ffffff;--topbar-h:52px;color-scheme:dark}}
  :root[data-theme="light"]{{--bg:#f2f2f2;--panel:#ffffff;--panel2:#e6e8f2;--code-bg:#f7f7f7;--border:#cccccc;--border-hover:#8892bf;--th-bg:#eceef6;--text:#333333;--muted:#666666;--accent:#4f5b93;--accent-soft:rgba(79,91,147,.12);--btn-text:#ffffff;--link:#336699;--ok-text:#047857;--warn-text:#b45309;--err-text:#b91c1c;--info-text:#336699;--teal-text:#4f5b93;--h1-border:#c4c9df;--tb-bg:#8892bf;--tb-border:#4f5b93;--tb-active:#4f5b93;--tb-text:#ffffff;--tb-pill-bg:rgba(53,61,102,.32);--tb-pill-border:rgba(255,255,255,.28);--side-bg:#333333;--side-border:#444444;--side-text:#d4d4d4;--side-muted:#999999;--side-hover:#404040;--side-active:#4f5b93;--side-active-text:#ffffff;color-scheme:light}}
  *{{box-sizing:border-box}}
  body{{margin:0;background:var(--bg);color:var(--text);font:14px/1.55 "Fira Sans",ui-sans-serif,system-ui,-apple-system,sans-serif;min-height:100vh;display:flex;flex-direction:column;overflow-x:hidden}}
  .topbar{{position:sticky;top:0;z-index:30;height:var(--topbar-h);background:var(--tb-bg);border-bottom:4px solid var(--tb-border);display:flex;align-items:stretch;justify-content:space-between;gap:8px;padding:0 14px;color:var(--tb-text);box-shadow:0 2px 6px rgba(0,0,0,.18)}}
  .tb-left,.tb-center,.tb-right{{display:flex;align-items:center;gap:6px;min-width:0}}
  .tb-center{{align-items:stretch;gap:0;overflow-x:auto}}
  .tb-right{{flex-shrink:0}}
  .tb-brand{{display:flex;align-items:center;gap:7px;font-weight:700;font-size:15px;white-space:nowrap;padding-right:6px;color:#ffffff}}
  .lyn-mark{{display:inline-flex;align-items:center;justify-content:center;padding:2px 12px 4px;border-radius:999px;background:#4f5b93;border:2px solid rgba(255,255,255,.8);color:#ffffff;font:italic 800 20px/1.05 ui-sans-serif,system-ui,sans-serif}}
  .icon-btn{{background:var(--tb-pill-bg);border:1px solid var(--tb-pill-border);color:#ffffff;width:28px;height:28px;padding:0;border-radius:3px;cursor:pointer;display:inline-flex;align-items:center;justify-content:center;font-size:13px}}
  .top-nav{{background:none;border:none;color:var(--tb-text);padding:0 11px;cursor:pointer;font:500 13px/1 ui-sans-serif,system-ui;white-space:nowrap;display:inline-flex;align-items:center;opacity:.92}}
  .top-nav.active{{background:var(--tb-active);color:#ffffff;opacity:1}}
  .pill{{display:inline-flex;align-items:center;gap:5px;height:28px;padding:0 9px;border-radius:3px;font-size:12px;background:var(--tb-pill-bg);border:1px solid var(--tb-pill-border);color:#ffffff;cursor:pointer;text-decoration:none;white-space:nowrap}}
  .shell{{display:flex;flex:1;min-height:calc(100vh - var(--topbar-h));min-width:0}}
  aside.sidebar{{width:228px;background:var(--side-bg);color:var(--side-text);border-right:1px solid var(--side-border);padding:14px 10px;display:flex;flex-direction:column;gap:3px;flex-shrink:0;position:sticky;top:var(--topbar-h);height:calc(100vh - var(--topbar-h));overflow-y:auto}}
  body.sidebar-collapsed aside.sidebar{{width:0;padding:0;border-right:none;overflow:hidden}}
  .side-group{{font-size:11px;font-weight:700;letter-spacing:.06em;text-transform:uppercase;color:var(--side-muted);padding:12px 10px 4px;border-bottom:1px dotted rgba(255,255,255,.12);margin-bottom:4px}}
  .nav{{background:none;border:none;color:var(--side-text);text-align:left;padding:7px 10px;border-radius:3px;cursor:pointer;font:500 13px/1.3 ui-sans-serif,system-ui;display:flex;justify-content:space-between;align-items:center;gap:8px;width:100%}}
  .nav:hover{{background:var(--side-hover);color:#ffffff}}
  .nav.active{{background:var(--side-active);color:var(--side-active-text)}}
  .nav-count{{font:600 11px/1 ui-monospace,monospace;padding:2px 6px;border-radius:3px;background:rgba(255,255,255,.1)}}
  main{{flex:1;padding:20px 24px;overflow-x:hidden;min-width:0}}
  h1{{margin:0 0 18px;padding-bottom:8px;border-bottom:1px solid var(--h1-border);font-size:20px;font-weight:600;display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap}}
  .grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(175px,1fr));gap:14px;margin-bottom:20px}}
  .stat{{background:var(--panel);border:1px solid var(--border);border-top:3px solid var(--accent);border-radius:3px;padding:14px 16px}}
  .stat .label{{font-size:11px;color:var(--muted);text-transform:uppercase;letter-spacing:.05em}}
  .stat .val{{font-size:24px;font-weight:700;margin-top:4px}}
  .card{{background:var(--panel);border:1px solid var(--border);border-radius:3px;margin-bottom:18px;overflow-x:auto}}
  .card-head{{display:flex;justify-content:space-between;align-items:center;padding:10px 16px;border-bottom:1px solid var(--border);background:var(--th-bg);font-weight:600;font-size:12px;color:var(--muted);text-transform:uppercase;letter-spacing:.05em;gap:10px}}
  table{{width:100%;border-collapse:collapse;font-size:13px}}
  th,td{{padding:9px 14px;border-bottom:1px solid var(--border);text-align:left;vertical-align:top}}
  th{{color:var(--muted);font-weight:600;font-size:12px;background:var(--th-bg)}}
  code,pre{{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12px}}
  pre{{margin:0;padding:14px;background:var(--code-bg);overflow:auto;max-height:340px;border-radius:3px;border:1px solid var(--border)}}
  .badge{{display:inline-block;padding:2px 7px;border-radius:3px;font-size:11px;font-weight:600;font-family:ui-monospace,monospace}}
  .b-get{{background:rgba(16,185,129,.15);color:var(--ok-text)}}
  .b-post{{background:rgba(59,130,246,.16);color:var(--info-text)}}
  .b-err{{background:rgba(244,63,94,.18);color:var(--err-text)}}
  .b-warn{{background:rgba(245,158,11,.18);color:var(--warn-text)}}
  .b-attr{{background:var(--accent-soft);color:var(--teal-text);margin-right:4px}}
  .btn{{background:var(--accent);color:var(--btn-text);border:none;padding:7px 13px;border-radius:3px;font:600 12px/1 ui-sans-serif,system-ui;cursor:pointer}}
  .btn.sec{{background:var(--panel2);border:1px solid var(--border);color:var(--text)}}
  .btn.sm{{padding:4px 9px;font-size:11px}}
  .env-val{{word-break:break-all}} .env-actions{{white-space:nowrap;text-align:right;width:1%}}
  .row{{display:flex;gap:10px;align-items:center;flex-wrap:wrap}}
  input,textarea,select{{background:var(--code-bg);border:1px solid var(--border);color:var(--text);border-radius:3px;padding:7px 10px;font:13px ui-monospace,monospace}}
  textarea{{width:100%;min-height:84px;resize:vertical}}
  .pad{{padding:16px}}
  .muted{{color:var(--muted)}}
  a{{color:var(--link);text-decoration:none}}
{UI_CSS}
</style>
</head>
<body>
<header class="topbar">
  <div class="tb-left">
    <button class="icon-btn" id="toggle-sidebar" title="Toggle sidebar">☰</button>
    <div class="tb-brand"><span class="lyn-mark">lyn</span> Studio</div>
  </div>
  <nav class="tb-center">
    <button class="top-nav active" data-tab="overview">Overview</button>
    <button class="top-nav" data-tab="routes">Routes &amp; RPC</button>
    <button class="top-nav" data-tab="graph">Components</button>
    <button class="top-nav" data-tab="live">Live Hub</button>
    <button class="top-nav" data-tab="queue">Jobs &amp; Queue</button>
    <button class="top-nav" data-tab="database">Database</button>
    <button class="top-nav" data-tab="profiler">Profiler</button>
    <button class="top-nav" data-tab="diagnostics">Diagnostics</button>
    <button class="top-nav" data-tab="ui">UI Kit</button>
  </nav>
  <div class="tb-right">
    <button class="pill" id="tb-py" onclick="switchTab('overview','summary')">Python {py_ver}</button>
    <button class="pill" id="tb-live" onclick="switchTab('live','channels')">Live: —</button>
    <button class="icon-btn" id="toggle-theme" title="Switch theme">☀</button>
    <button class="icon-btn" onclick="loadTab(activeTab, activeSub)" title="Refresh">↻</button>
    <a class="pill" href="/_lyn/admin" title="Application Admin Console">Admin ↗</a>
    <a class="pill" href="/">App ↗</a>
  </div>
</header>
<div class="shell">
  <aside class="sidebar" id="sidebar"></aside>
  <main id="studio-main"></main>
</div>
<script>
const API = {base_js} + '/api/';
const RPC_URL = {rpc_js};
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}}[c]));
async function api(path, opts = {{}}) {{
  const res = await fetch(API + path, {{
    ...opts,
    headers: {{ 'X-Lyn-Studio': '1', ...(opts.body ? {{'Content-Type':'application/json'}} : {{}}), ...(opts.headers || {{}}) }}
  }});
  return res.json();
}}
let activeTab = 'overview', activeSub = null;
function switchTab(tab, sub = null) {{
  activeTab = tab; activeSub = sub;
  document.querySelectorAll('.top-nav').forEach(b => b.classList.toggle('active', b.dataset.tab === tab));
  loadTab(tab, sub);
}}
window.switchTab = switchTab;
document.querySelectorAll('.top-nav').forEach(b => {{ b.onclick = () => switchTab(b.dataset.tab, null); }});
document.getElementById('toggle-sidebar').onclick = () => document.body.classList.toggle('sidebar-collapsed');
document.getElementById('toggle-theme').onclick = () => {{
  const next = document.documentElement.dataset.theme === 'light' ? 'dark' : 'light';
  document.documentElement.dataset.theme = next;
  try {{ localStorage.setItem('lyn_studio_theme', next); }} catch {{}}
}};
const setSidebar = html => {{ document.getElementById('sidebar').innerHTML = html; }};
const setMain = html => {{ document.getElementById('studio-main').innerHTML = html; }};
async function refreshChrome() {{
  try {{
    const ov = await api('overview');
    document.getElementById('tb-py').textContent = `Python ${{ov.pythonVersion}} · lyn-python`;
    document.getElementById('tb-live').textContent = `Live: ${{ov.liveChannelsCount}} ch · #${{ov.liveCursor}}`;
  }} catch (_) {{}}
}}
async function loadTab(tab, sub = null) {{
  refreshChrome();
  if (tab === 'overview') return renderOverview(sub || 'summary');
  if (tab === 'routes') return renderRoutes(sub || 'pages');
  if (tab === 'graph') return renderGraph();
  if (tab === 'live') return renderLive(sub || 'channels');
  if (tab === 'queue') return renderQueue(sub || 'all');
  if (tab === 'database') return renderDatabase(sub);
  if (tab === 'profiler') return renderProfiler(sub || 'all');
  if (tab === 'diagnostics') return renderDiagnostics(sub || 'check');
  if (tab === 'ui') return renderUi(sub || 'catalog');
}}
async function renderOverview(sub) {{
  activeSub = sub;
  const d = await api('overview');
  const envEntries = envRowsFrom(d.env);
  setSidebar(`
    <div class="side-group">Overview</div>
    <button class="nav ${{sub==='summary'?'active':''}}" onclick="renderOverview('summary')"><span>Health &amp; Summary</span></button>
    <button class="nav ${{sub==='env'?'active':''}}" onclick="renderOverview('env')"><span>Environment</span><span class="nav-count">${{envEntries.length}}</span></button>
    <div class="side-group">Quick Jump</div>
    <button class="nav" onclick="switchTab('routes','pages')"><span>Pages</span><span class="nav-count">${{d.pagesCount}}</span></button>
    <button class="nav" onclick="switchTab('routes','endpoints')"><span>JSON Endpoints</span><span class="nav-count">${{d.endpointsCount}}</span></button>
    <button class="nav" onclick="switchTab('routes','rpc')"><span>RPC Playground</span><span class="nav-count">${{d.serverFunctionsCount}}</span></button>
    <button class="nav" onclick="switchTab('live','channels')"><span>Live Hub</span><span class="nav-count">${{d.liveChannelsCount}}</span></button>
  `);
  if (sub === 'env') {{
    renderEnvTable(envEntries);
    return;
  }}
  setMain(`
    <h1>Project Overview <span class="badge b-attr">lyn-python v${{esc(d.version)}}</span></h1>
    <div class="grid">
      <div class="stat"><div class="label">Python Runtime</div><div class="val">${{esc(d.pythonVersion)}}</div></div>
      <div class="stat"><div class="label">.lynpy Files</div><div class="val">${{d.filesCount}}</div></div>
      <div class="stat"><div class="label">Components (Static / Int.)</div><div class="val">${{d.staticComponentsCount}} / ${{d.interactiveComponentsCount}}</div></div>
      <div class="stat"><div class="label">Pages / Endpoints</div><div class="val">${{d.pagesCount}} / ${{d.endpointsCount}}</div></div>
      <div class="stat"><div class="label">Server Functions (RPC)</div><div class="val">${{d.serverFunctionsCount}}</div></div>
      <div class="stat"><div class="label">Live Channels</div><div class="val">${{d.liveChannelsCount}}</div></div>
    </div>
    <div class="card"><div class="card-head"><span>Runtime Configuration</span><span class="badge ${{d.hotReload?'b-get':'b-warn'}}">Hot Reload: ${{d.hotReload?'ON':'OFF'}}</span></div><table>
      <tr><th style="width:200px">Project Root</th><td><code>${{esc(d.root)}}</code></td></tr>
      <tr><th>Navigation Mode</th><td><span class="badge b-post">${{esc(d.navigation)}}</span></td></tr>
      <tr><th>Server RPC Endpoint</th><td><code>POST ${{esc(d.rpcPath)}}</code></td></tr>
      <tr><th>Realtime Live Endpoint</th><td><code>GET ${{esc(d.livePath)}}?stream=1</code></td></tr>
    </table></div>
  `);
}}
async function renderRoutes(sub) {{
  activeSub = sub;
  const d = await api('routes');
  setSidebar(`
    <div class="side-group">Routes &amp; RPC</div>
    <button class="nav ${{sub==='pages'?'active':''}}" onclick="renderRoutes('pages')"><span>Pages</span><span class="nav-count">${{d.pages.length}}</span></button>
    <button class="nav ${{sub==='endpoints'?'active':''}}" onclick="renderRoutes('endpoints')"><span>JSON Endpoints</span><span class="nav-count">${{d.endpoints.length}}</span></button>
    <button class="nav ${{sub==='rpc'?'active':''}}" onclick="renderRoutes('rpc')"><span>RPC Playground</span><span class="nav-count">${{d.rpcs.length}}</span></button>
  `);
  if (sub === 'rpc') {{
    const opts = d.rpcs.map(r=>`<option value="${{esc(r.name)}}">${{esc(r.name)}}(${{esc(r.params.map(p=>p.name).join(', '))}})</option>`).join('');
    setMain(`<h1>RPC Playground</h1><div class="card"><div class="card-head"><span>Invoke Python Server Function</span><code>POST ${{esc(RPC_URL)}}</code></div><div class="pad"><div class="row" style="margin-bottom:10px"><select id="rpc-fn" style="flex:1">${{opts||'<option value="">No RPCs</option>'}}</select><button class="btn" id="rpc-run">Run RPC</button></div><textarea id="rpc-args">[]</textarea><pre id="rpc-out" style="margin-top:12px">Select a server function and click Run RPC.</pre></div></div>`);
    document.getElementById('rpc-run').onclick = async () => {{
      const fn = document.getElementById('rpc-fn').value;
      const out = document.getElementById('rpc-out');
      if (!fn) return;
      let args; try {{ args = JSON.parse(document.getElementById('rpc-args').value||'[]'); }} catch (e) {{ out.textContent='Invalid JSON: '+e.message; return; }}
      const res = await fetch(RPC_URL, {{ method:'POST', headers:{{'Content-Type':'application/json','X-Lyn-Rpc':'1'}}, body:JSON.stringify({{fn, args}}) }});
      out.textContent = `HTTP ${{res.status}}\\n` + await res.text();
    }};
    return;
  }}
  if (sub === 'endpoints') {{
    setMain(`<h1>JSON &amp; Multipart Endpoints</h1><div class="card"><table><thead><tr><th>Methods</th><th>Path</th><th>Handler</th><th>Source</th></tr></thead><tbody>${{d.endpoints.map(e=>`<tr><td>${{e.methods.map(m=>`<span class="badge b-post">${{esc(m)}}</span>`).join(' ')}}</td><td><code>${{esc(e.pattern)}}</code></td><td><code>${{esc(e.fn)}}()</code></td><td><code>${{esc(e.file)}}:${{e.line}}</code></td></tr>`).join('')||'<tr><td colspan="4" class="muted">No endpoints.</td></tr>'}}</tbody></table></div>`);
    return;
  }}
  setMain(`<h1>.lynpy Pages</h1><div class="card"><table><thead><tr><th>Path</th><th>Component</th><th>JS Footprint</th><th>Source</th></tr></thead><tbody>${{d.pages.map(p=>`<tr><td><a href="${{esc(p.pattern)}}"><code>GET ${{esc(p.pattern)}}</code></a></td><td><code>&lt;${{esc(p.component)}} /&gt;</code></td><td><span class="badge ${{p.interactive?'b-post':'b-get'}}">${{p.interactive?'Interactive Island':'Static (0 B JS)'}}</span></td><td><code>${{esc(p.file)}}:${{p.line}}</code></td></tr>`).join('')||'<tr><td colspan="4" class="muted">No pages.</td></tr>'}}</tbody></table></div>`);
}}
// --- COMPONENT GRAPH (the same view in every Lyn port: studio-graph.js) ---
async function renderGraph() {{
  activeSub = null;
  setSidebar(`<div class="side-group">Components</div><div class="muted" style="padding:8px 10px;font-size:12px">Props, what renders what, and who reads or writes each context. Click a box to see its details; scroll to zoom, drag to move.</div>`);
  setMain('<h1>Component graph <button class="btn sec" onclick="renderGraph()">Refresh</button></h1><div id="lyn-graph"><p class="muted">Reading the project…</p></div>');
  let data;
  try {{ data = await api('graph'); }} catch (e) {{ data = {{ error: String(e && e.message || e) }}; }}
  const box = document.getElementById('lyn-graph');
  if (!box) return;
  if (!data || data.error || !Array.isArray(data.components)) {{ box.innerHTML = `<div class="card pad"><span class="badge b-err">Error</span> ${{esc((data && data.error) || 'The graph could not be read')}}</div>`; return; }}
  LynGraph.mount(box, data);
}}
async function renderLive(sub) {{
  activeSub = sub;
  const d = await api('live');
  setSidebar(`<div class="side-group">Realtime Live Hub</div><button class="nav active" onclick="renderLive('channels')"><span>Channels</span><span class="nav-count">${{d.channels.length}}</span></button>`);
  setMain(`<h1>Realtime Live Hub <span class="badge b-attr">Cursor #${{d.cursor}}</span></h1><div class="card"><div class="pad"><div class="row"><input id="live-ch" value="${{esc(d.channels[0]||'tasks')}}" /><input id="live-pl" value='{{"ping":true}}' style="flex:1" /><button class="btn" id="live-send">Notify Channel</button></div></div></div><div class="card"><table><thead><tr><th>ID</th><th>Channel</th><th>Payload</th></tr></thead><tbody>${{d.events.map(e=>`<tr><td><code>#${{e.id}}</code></td><td><code>${{esc(e.channel)}}</code></td><td><code>${{esc(JSON.stringify(e.payload))}}</code></td></tr>`).join('')||'<tr><td colspan="3" class="muted">No events yet.</td></tr>'}}</tbody></table></div>`);
  document.getElementById('live-send').onclick = async () => {{
    const channel = document.getElementById('live-ch').value;
    let payload = null; try {{ payload = JSON.parse(document.getElementById('live-pl').value||'null'); }} catch {{}}
    await api('live/notify', {{ method:'POST', body:JSON.stringify({{channel, payload}}) }});
    renderLive(sub);
  }};
}}
async function renderQueue(sub) {{
  activeSub = sub;
  const d = await api('queue');
  const jobs = d.recent || [];
  setSidebar(`<div class="side-group">Durable Job Queue</div><button class="nav active" onclick="renderQueue('all')"><span>Recent Jobs</span><span class="nav-count">${{jobs.length}}</span></button>`);
  setMain(`<h1>Durable Job Queue</h1><div class="grid"><div class="stat"><div class="label">Queued</div><div class="val">${{d.queued||0}}</div></div><div class="stat"><div class="label">Running</div><div class="val">${{d.running||0}}</div></div><div class="stat"><div class="label">Completed</div><div class="val">${{d.completed||0}}</div></div><div class="stat"><div class="label">Failed</div><div class="val">${{d.failed||0}}</div></div></div><div class="card"><table><thead><tr><th>ID</th><th>Job</th><th>Status</th><th>Progress</th><th>Message</th></tr></thead><tbody>${{jobs.map(j=>`<tr><td><code>${{esc(j.id)}}</code></td><td><code>${{esc(j.name)}}</code></td><td><span class="badge b-post">${{esc(j.status)}}</span></td><td><code>${{j.percent||0}}%</code></td><td>${{esc(j.message||j.error||'—')}}</td></tr>`).join('')||'<tr><td colspan="5" class="muted">No jobs dispatched yet.</td></tr>'}}</tbody></table></div>`);
}}
async function renderProfiler(sub) {{
  activeSub = sub;
  const d = await api('profiler');
  const entries = d.entries || [];
  setSidebar(`<div class="side-group">Request Profiler</div><button class="nav active" onclick="renderProfiler('all')"><span>All Requests</span><span class="nav-count">${{entries.length}}</span></button>`);
  setMain(`<h1>Request Profiler <button class="btn sec" id="prof-clear">Clear Log</button></h1><div class="card"><table><thead><tr><th>Time</th><th>Method</th><th>Path</th><th>Status</th><th>Duration</th></tr></thead><tbody>${{entries.map(e=>`<tr><td><code>${{esc(e.time)}}</code></td><td><span class="badge b-get">${{esc(e.method)}}</span></td><td><code>${{esc(e.path)}}</code></td><td><span class="badge ${{e.status<400?'b-get':'b-err'}}">${{e.status}}</span></td><td><code>${{e.durationMs}} ms</code></td></tr>`).join('')||'<tr><td colspan="5" class="muted">No requests recorded.</td></tr>'}}</tbody></table></div>`);
  document.getElementById('prof-clear').onclick = async () => {{ await api('profiler/clear', {{method:'POST', body:'{{}}'}}); renderProfiler(sub); }};
}}
async function renderDiagnostics(sub) {{
  activeSub = sub;
  const d = await api('diagnostics');
  setSidebar(`<div class="side-group">Diagnostics</div><button class="nav active" onclick="renderDiagnostics('check')"><span>lynpy check</span><span class="nav-count">${{d.errors.length}}</span></button>`);
  setMain(`<h1>Compiler Diagnostics <span class="badge ${{d.ok?'b-get':'b-err'}}">${{d.ok?'0 PROBLEMS':d.errors.length+' ERROR(S)'}}</span></h1><div class="card"><div class="card-head"><span>Compiled .lynpy Files &amp; Tree-Shaken JS</span><span>${{d.files.length}} files</span></div><table><thead><tr><th>File</th><th>Components</th><th>Emitted JS</th><th>Modules</th><th>py Helpers</th></tr></thead><tbody>${{d.files.map(f=>`<tr><td><code>${{esc(f.file)}}</code></td><td>${{f.components.map(c=>`<span class="badge ${{c.interactive?'b-post':'b-get'}}">${{esc(c.name)}}</span>`).join(' ')||'<span class="muted">endpoints/helpers</span>'}}</td><td><code>${{f.jsBytes}} B</code></td><td>${{f.modules.map(m=>`<span class="badge b-attr">${{esc(m)}}</span>`).join('')||'—'}}</td><td>${{f.pyHelpers.map(h=>`<code>${{esc(h)}}</code>`).join(' ')||'—'}}</td></tr>`).join('')}}</tbody></table></div>`);
}}
{UI_JS}
{DATABASE_JS}
{ENV_JS}
loadTab('overview', 'summary');
</script>
<script>
{GRAPH_JS}</script>
</body>
</html>"""
