"""Configuration loader for lyn-python projects (`lyn.json`)."""

from __future__ import annotations

import json
import os
from typing import Any, Callable

from .env import Env

# Headers added to every framework response that doesn't set its own. Set a name to None (or "") in
# `Config.security_headers` / lyn.json "security_headers" to leave that header out.
DEFAULT_SECURITY_HEADERS: dict[str, str | None] = {
    "x-content-type-options": "nosniff",
    "x-frame-options": "SAMEORIGIN",
    "referrer-policy": "strict-origin-when-cross-origin",
    "cross-origin-opener-policy": "same-origin",
}
DEFAULT_HSTS = "max-age=31536000"


class Config:
    def __init__(self, root: str | None = None) -> None:
        self.root: str = os.path.abspath(root or os.getcwd())
        # The app's name (lyn.json "name"): the Admin Console's title is "<name> Admin"
        self.name: str | None = None
        self.sources: list[str] = ["ui"]
        self.pages_dir: str | bool | None = "ui/pages"
        self.cache_dir: str = ".lyn-cache"
        self.navigation: str = "spa"
        self.bootstrap: str | None = None
        self.public_dir: str = "public"
        # Where `lynpy ui:add`, Studio's UI kit and the generators put components (None: components/ in the first
        # source folder that isn't the pages folder, which is ui/components)
        self.components_dir: str | None = None
        # The default SQLite database, used when the bootstrap file connects none (opened on the first query)
        self.database: str | None = None
        self.migrations_dir: str = "database/migrations"
        # The port `lynpy serve` listens on unless --port is given
        self.port: int = 8080
        self.rpc_path: str = "/_lyn/rpc"
        self.live_path: str = "/_lyn/live"
        self.assets_path: str = "/_lyn/assets"
        self.hot_reload: bool = False
        self.studio: bool | None = None
        self.studio_path: str = "/_lyn/studio"
        # Extra Host names (besides localhost / 127.0.0.1 / [::1]) Lyn Studio answers on.
        self.studio_hosts: list[str] = []
        # Show real exception messages in 500 responses. None: on with hot reload (`lynpy serve`), off otherwise.
        self.debug: bool | None = None
        # Largest request body read, in bytes; bigger requests get HTTP 413.
        self.max_body_bytes: int = 16 * 1024 * 1024
        # Largest JSON body (RPC calls, JSON endpoints), in bytes; bigger ones get HTTP 413.
        self.max_json_bytes: int = 1024 * 1024
        # live() event streams (`/_lyn/live?stream=1`) open at once in this process, and for one client address.
        # Past the limits: HTTP 503 and 429.
        self.max_live_streams: int = 200
        self.max_live_streams_per_client: int = 20
        # Default security headers (see DEFAULT_SECURITY_HEADERS); a response's own header always wins.
        self.security_headers: dict[str, str | None] = dict(DEFAULT_SECURITY_HEADERS)
        # Strict-Transport-Security on HTTPS responses: None sends DEFAULT_HSTS in production only, False never,
        # True or a header value always.
        self.hsts: str | bool | None = None
        # Reverse proxies (addresses or CIDR ranges) whose X-Forwarded-For names the client (Request.client_ip).
        # Default: the comma-separated LYN_TRUSTED_PROXIES env var; with none, the socket peer is the client.
        self.trusted_proxies: list[str] = [
            p.strip() for p in (os.environ.get("LYN_TRUSTED_PROXIES") or "").split(",") if p.strip()
        ]
        # Other origins (https://app.example) whose pages may call server functions; CORS headers are up to the app.
        self.rpc_origins: list[str] = []
        # Names of middleware (Middleware.define) that run around every request, the first one outermost
        self.middleware: list[str] = []
        self.csrf_verifier: Callable[[Any], bool] | None = None
        self.auth_resolver: Callable[[Any], Any] | None = None
        self.rpc_guard: Callable[..., bool] | None = None

    @classmethod
    def load_file(cls, path: str) -> Config:
        abs_path = os.path.abspath(path)
        if os.path.isdir(abs_path):
            root_dir = abs_path
            cfg_file = os.path.join(abs_path, "lyn.json")
        else:
            root_dir = os.path.dirname(abs_path)
            cfg_file = abs_path

        cfg = cls(root=root_dir)
        if os.path.isfile(cfg_file):
            with open(cfg_file, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data.get("name"), str) and data["name"].strip():
                cfg.name = data["name"].strip()
            if isinstance(data.get("sources"), list):
                cfg.sources = [str(s) for s in data["sources"]]
            elif isinstance(data.get("sources"), dict):
                cfg.sources = [str(k) for k in data["sources"].keys()]
            if "pages" in data:
                cfg.pages_dir = data["pages"]
            if data.get("cache"):
                cfg.cache_dir = str(data["cache"])
            if data.get("navigation"):
                cfg.navigation = str(data["navigation"])
            if data.get("bootstrap"):
                cfg.bootstrap = str(data["bootstrap"])
            if data.get("public"):
                cfg.public_dir = str(data["public"])
            if data.get("components"):
                cfg.components_dir = str(data["components"])
            if data.get("database"):
                cfg.database = str(data["database"])
            if data.get("migrations"):
                cfg.migrations_dir = str(data["migrations"])
            if data.get("port"):
                cfg.port = int(data["port"])
            if data.get("rpc_path"):
                cfg.rpc_path = str(data["rpc_path"])
            if data.get("live_path"):
                cfg.live_path = str(data["live_path"])
            if data.get("assets_path"):
                cfg.assets_path = str(data["assets_path"])
            if "studio" in data:
                cfg.studio = bool(data["studio"])
            if data.get("studio_path"):
                cfg.studio_path = str(data["studio_path"])
            if isinstance(data.get("studio_hosts"), list):
                cfg.studio_hosts = [str(h) for h in data["studio_hosts"]]
            if "debug" in data:
                cfg.debug = bool(data["debug"])
            if data.get("max_body_bytes"):
                cfg.max_body_bytes = int(data["max_body_bytes"])
            if data.get("max_json_bytes"):
                cfg.max_json_bytes = int(data["max_json_bytes"])
            if data.get("max_live_streams"):
                cfg.max_live_streams = int(data["max_live_streams"])
            if data.get("max_live_streams_per_client"):
                cfg.max_live_streams_per_client = int(data["max_live_streams_per_client"])
            if isinstance(data.get("security_headers"), dict):
                for name, val in data["security_headers"].items():
                    cfg.security_headers[str(name).lower()] = None if val in (None, False, "") else str(val)
            if "hsts" in data:
                cfg.hsts = data["hsts"]
            if isinstance(data.get("trusted_proxies"), list):
                cfg.trusted_proxies = [str(p) for p in data["trusted_proxies"]]
            if isinstance(data.get("rpc_origins"), list):
                cfg.rpc_origins = [str(o) for o in data["rpc_origins"]]
            if isinstance(data.get("middleware"), list):
                cfg.middleware = [str(m) for m in data["middleware"]]
        return cfg

    @property
    def source_paths(self) -> list[str]:
        paths = [os.path.abspath(os.path.join(self.root, s)) for s in self.sources]
        comps = self.components_path
        # A components folder outside every source folder is one too: its components belong to the project
        if comps and not any(comps == p or comps.startswith(p + os.sep) for p in paths):
            paths.append(comps)
        return paths

    @property
    def pages_path(self) -> str | None:
        if self.pages_dir is False or self.pages_dir is None:
            return None
        return os.path.abspath(os.path.join(self.root, str(self.pages_dir)))

    @property
    def components_path(self) -> str | None:
        """The components folder lyn.json names ("components"), or None when it names none."""
        return os.path.abspath(os.path.join(self.root, self.components_dir)) if self.components_dir else None

    @property
    def database_path(self) -> str | None:
        return os.path.abspath(os.path.join(self.root, self.database)) if self.database else None

    @property
    def migrations_path(self) -> str:
        return os.path.abspath(os.path.join(self.root, self.migrations_dir))

    @property
    def cache_path(self) -> str:
        return os.path.abspath(os.path.join(self.root, self.cache_dir))

    @property
    def public_path(self) -> str:
        return os.path.abspath(os.path.join(self.root, self.public_dir))

    @property
    def bootstrap_path(self) -> str | None:
        if not self.bootstrap:
            return None
        return os.path.abspath(os.path.join(self.root, self.bootstrap))

    def studio_enabled(self) -> bool:
        """Studio is never on in production (`LYN_ENV` / `APP_ENV` = production), whatever lyn.json says."""
        if Env.is_production():
            return False
        return bool(self.hot_reload) if self.studio is None else bool(self.studio)

    def hmr_enabled(self) -> bool:
        """Hot Module Replacement is never on in production (`LYN_ENV` / `APP_ENV` = production)."""
        return bool(self.hot_reload and not Env.is_production())

    def debug_enabled(self) -> bool:
        """Real exception messages in 500 answers: never in production, whatever lyn.json says."""
        if Env.is_production():
            return False
        return bool(self.hot_reload) if self.debug is None else bool(self.debug)

    def hsts_value(self) -> str | None:
        """The Strict-Transport-Security value for an HTTPS response, or None."""
        if self.hsts is False:
            return None
        if self.hsts is None:
            return DEFAULT_HSTS if Env.is_production() else None
        if self.hsts is True:
            return DEFAULT_HSTS
        return str(self.hsts) or None
