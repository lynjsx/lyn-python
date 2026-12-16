"""Configuration loader for lyn-python projects (`lyn.json`)."""

from __future__ import annotations

import json
import os
from typing import Any, Callable


class Config:
    def __init__(self, root: str | None = None) -> None:
        self.root: str = os.path.abspath(root or os.getcwd())
        self.sources: list[str] = ["ui"]
        self.pages_dir: str | bool | None = "ui/pages"
        self.cache_dir: str = ".lyn-cache"
        self.navigation: str = "spa"
        self.bootstrap: str | None = None
        self.public_dir: str = "public"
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
        return cfg

    @property
    def source_paths(self) -> list[str]:
        return [os.path.abspath(os.path.join(self.root, s)) for s in self.sources]

    @property
    def pages_path(self) -> str | None:
        if self.pages_dir is False or self.pages_dir is None:
            return None
        return os.path.abspath(os.path.join(self.root, str(self.pages_dir)))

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
        return bool(self.hot_reload) if self.studio is None else bool(self.studio)

    def debug_enabled(self) -> bool:
        return bool(self.hot_reload) if self.debug is None else bool(self.debug)
