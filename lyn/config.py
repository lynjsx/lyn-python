"""Configuration loader for lyn-python projects (`lyn.json`)."""

from __future__ import annotations

import difflib
import json
import logging
import os
import re
from typing import Any, Callable

from ._sources import EXTENSIONS, discover
from .env import Env
from .errors import LynError

# Headers added to every framework response that doesn't set its own. Set a name to None (or "") in
# `Config.security_headers` / lyn.json "security_headers" to leave that header out.
DEFAULT_SECURITY_HEADERS: dict[str, str | None] = {
    "x-content-type-options": "nosniff",
    "x-frame-options": "SAMEORIGIN",
    "referrer-policy": "strict-origin-when-cross-origin",
    "cross-origin-opener-policy": "same-origin",
}
DEFAULT_HSTS = "max-age=31536000"


log = logging.getLogger("lyn.config")
_reported: set[str] = set()


class ConfigError(LynError, ValueError):
    """lyn.json can't be read, or says something the app must not run without."""


class _WrongType(Exception):
    """The message says what the value must be."""


def _read_text(value: Any) -> str:
    if not isinstance(value, str) or "\x00" in value:
        raise _WrongType("text")
    return value.strip() or value


def _read_pages(value: Any) -> str | bool:
    if value is False or isinstance(value, str):
        return value
    raise _WrongType("a folder's name, or false for no pages")


def _read_flag(value: Any) -> bool:
    if value == "" or value in (0, 1):
        return bool(value)
    raise _WrongType("true or false")


def _read_count(value: Any) -> int:
    number = int(value) if isinstance(value, str) and value.isascii() and value.isdigit() and len(value) < 19 else value
    number = int(number) if isinstance(number, float) and number.is_integer() else number  # 1e6
    if isinstance(number, bool) or not isinstance(number, int) or number < 1:
        raise _WrongType("a number above 0")
    return number


def _read_port(value: Any) -> int:
    try:
        port = _read_count(value)
    except _WrongType:
        port = 0
    if not 0 < port < 65536:
        raise _WrongType("a port number (1 to 65535)")
    return port


def _read_names(value: Any) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise _WrongType("a list of names")
    return list(value)


def _read_sources(value: Any) -> list[str]:
    # (an object's keys: a format of early versions)
    names = [str(k) for k in value] if isinstance(value, dict) else value
    if not isinstance(names, list) or not all(isinstance(v, str) and v for v in names):
        raise _WrongType('a list of folders, like ["ui"]')
    return list(names)


def _read_extension(value: Any) -> str:
    if value in EXTENSIONS:
        return str(value)
    raise _WrongType(" or ".join(f'"{e}"' for e in EXTENSIONS))


def _read_hsts(value: Any) -> str | bool:
    if isinstance(value, (bool, str)):
        return value
    raise _WrongType("true, false or the header's value")


# lyn.json's keys: the attribute of Config each sets, and what reads it (null is the default, and isn't read)
_KEYS: dict[str, tuple[str, Callable[[Any], Any]]] = {
    "name": ("name", _read_text),
    "sources": ("sources", _read_sources),
    "pages": ("pages_dir", _read_pages),
    "components": ("components_dir", _read_text),
    "extension": ("extension", _read_extension),
    "public": ("public_dir", _read_text),
    "bootstrap": ("bootstrap", _read_text),
    "database": ("database", _read_text),
    "migrations": ("migrations_dir", _read_text),
    "cache": ("cache_dir", _read_text),
    "navigation": ("navigation", _read_text),
    "port": ("port", _read_port),
    "rpc_path": ("rpc_path", _read_text),
    "live_path": ("live_path", _read_text),
    "assets_path": ("assets_path", _read_text),
    "studio": ("studio", _read_flag),
    "studio_path": ("studio_path", _read_text),
    "studio_hosts": ("studio_hosts", _read_names),
    "debug": ("debug", _read_flag),
    "max_body_bytes": ("max_body_bytes", _read_count),
    "max_json_bytes": ("max_json_bytes", _read_count),
    "max_live_streams": ("max_live_streams", _read_count),
    "max_live_streams_per_client": ("max_live_streams_per_client", _read_count),
    "hsts": ("hsts", _read_hsts),
    "trusted_proxies": ("trusted_proxies", _read_names),
    "rpc_origins": ("rpc_origins", _read_names),
    "middleware": ("middleware", _read_names),
}

# What decides which code runs and who may reach it: a wrong value of these is an error, never the default. Without its
# bootstrap file or its middleware, an app would answer without its sign-in and access rules.
_NEEDED = ("sources", "bootstrap", "middleware")


class Config:
    # True while `lynpy serve` runs the app: it is developed there, also after a build
    serving_for_development = False

    def __init__(self, root: str | None = None) -> None:
        self.root: str = os.path.abspath(root or os.getcwd())
        # What load_file() couldn't use of lyn.json, a sentence for each key
        self.problems: list[str] = []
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
        # What the generators name source files: "lynpy" or "lpy". Files of both are read
        self.extension: str = EXTENSIONS[0]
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
    def load_file(cls, path: str, *, report: bool = True) -> Config:
        """Reads lyn.json. `report=False`: what is wrong in it is only kept in `problems`, not logged too."""
        abs_path = os.path.abspath(path)
        if os.path.isdir(abs_path):
            root_dir = abs_path
            cfg_file = os.path.join(abs_path, "lyn.json")
        else:
            root_dir = os.path.dirname(abs_path)
            cfg_file = abs_path

        cfg = cls(root=root_dir)
        if os.path.isfile(cfg_file):
            cfg._read(cfg_file)
            for message in cfg.problems if report else ():
                if message not in _reported:  # (a command may read the file more than once)
                    _reported.add(message)
                    log.warning("%s", message)
        return cfg

    @classmethod
    def find_root(cls, folder: str) -> str | None:
        """The app's folder: `folder`, or the nearest one above it with a lyn.json. An app from before lyn.json, or one that
        another framework serves, is where its files are. None when there is no app."""
        here = os.path.abspath(folder)
        if os.path.isfile(os.path.join(here, "lyn.json")) or os.path.isfile(os.path.join(here, "bootstrap.py")):
            return folder
        if os.path.isdir(os.path.join(here, "ui")) and discover([os.path.join(here, "ui")]):
            return folder
        while os.path.dirname(here) != here:
            here = os.path.dirname(here)
            if os.path.isfile(os.path.join(here, "lyn.json")):
                return here
        return None

    def was_built(self) -> bool:
        """Whether `lynpy build` compiled this app, and its .env doesn't say where it is (the bootstrap file reads that one
        only later)."""
        if Config.serving_for_development or self.hot_reload:
            return False
        try:
            compiled = os.listdir(os.path.join(self.cache_path, "compiled"))
        except OSError:
            return False
        if not any(re.search(r"\.[0-9a-f]{12}\.py\Z", name) for name in compiled):
            return False
        try:
            with open(os.path.join(self.root, ".env"), encoding="utf-8-sig", errors="replace") as fh:
                return not any(re.match(r"\s*(?:export\s+)?(?:LYN_ENV|APP_ENV)\s*=\s*[^\s#]", line) for line in fh)
        except OSError:
            return True

    def _read(self, path: str) -> None:
        """Takes over what lyn.json sets. A key with a value of the wrong type keeps its default and is named, once,
        in the log; the other keys still count. Those of _NEEDED raise. Keys this version doesn't know are left alone,
        unless one looks like a key that isn't set: then it is named too."""
        with open(path, "r", encoding="utf-8-sig") as fh:
            text = fh.read()
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ConfigError(f"{path} isn't valid JSON: {exc.msg} (line {exc.lineno}, column {exc.colno})") from None
        except RecursionError:
            raise ConfigError(f"{path} isn't valid JSON: it is nested too deep") from None
        if not isinstance(data, dict):
            raise ConfigError(f'{path} must hold a JSON object, like {{"sources": ["ui"]}}')
        for key, (attribute, read) in _KEYS.items():
            if key not in data:
                continue
            value = data[key]
            if value is None or (key not in _NEEDED and (value is False or value == "") and read not in (_read_pages, _read_flag, _read_hsts, _read_extension)):
                continue  # not set
            try:
                setattr(self, attribute, read(value))
            except _WrongType as exc:
                if key in _NEEDED:
                    raise ConfigError(f'{path}: "{key}" must be {exc}, not {self._shown(value)}') from None
                self._report(path, key, value, str(exc))
        headers = data.get("security_headers")
        if isinstance(headers, dict):
            for name, val in headers.items():
                if isinstance(val, int) and not isinstance(val, bool):
                    val = str(val)  # {"x-xss-protection": 0}
                if val is None or val is False or isinstance(val, str):
                    self.security_headers[str(name).lower()] = val or None
                else:
                    self._report(path, f"security_headers.{name}", val, "text, or null to leave the header out")
        elif headers is not None:
            self._report(path, "security_headers", headers, 'an object, like {"x-frame-options": "DENY"}')
        if self.navigation not in ("spa", "mpa"):
            self._report(path, "navigation", self.navigation, '"spa" or "mpa"', kept='"mpa"')
        known = [*_KEYS, "security_headers"]
        for key in data:
            meant = [] if key in known else difflib.get_close_matches(key.lower().replace("-", "_"), known, n=1, cutoff=0.75)
            if meant and meant[0] not in data:
                self.problems.append(f'{path}: Lyn has no key "{key}". Did you mean "{meant[0]}"?')

    @staticmethod
    def _shown(value: Any) -> str:
        shown = json.dumps(value, ensure_ascii=False)
        return shown if len(shown) <= 60 else shown[:60] + "..."

    def _report(self, path: str, key: str, value: Any, expected: str, kept: str = "the default") -> None:
        self.problems.append(f'{path}: "{key}" must be {expected}, not {self._shown(value)}. {kept[0].upper() + kept[1:]} is used.')

    def take_over(self, before: Config, now: Config) -> None:
        """Takes up what changed in lyn.json from one read to the next; what code set on this Config otherwise stays."""
        for attribute in [*(attribute for attribute, _ in _KEYS.values()), "security_headers", "problems"]:
            if getattr(now, attribute) != getattr(before, attribute):
                setattr(self, attribute, getattr(now, attribute))

    @property
    def title(self) -> str:
        """The <title> of a page that sets none: lyn.json's "name", or .env's APP_NAME, or the folder's name."""
        return (self.name or "").strip() or str(Env.get("APP_NAME", "")).strip() or os.path.basename(self.root) or "Lyn Python"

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
