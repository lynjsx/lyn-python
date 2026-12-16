"""Zero-dependency `.env` loader and typed environment helpers."""

from __future__ import annotations

import os
import re
from typing import Any


class Env:
    @classmethod
    def load(cls, path: str = ".env", *, overwrite: bool = False) -> dict[str, str]:
        if not path or not os.path.isfile(path):
            return {}

        loaded: dict[str, str] = {}
        with open(path, "r", encoding="utf-8") as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("export "):
                    line = line[7:].strip()
                if "=" not in line:
                    continue

                key, val = line.split("=", 1)
                key = key.strip()
                if not key:
                    continue

                val = val.strip()
                if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
                    quote = val[0]
                    val = val[1:-1]
                    if quote == '"':
                        val = (
                            val.replace(r"\n", "\n")
                            .replace(r"\r", "\r")
                            .replace(r"\t", "\t")
                            .replace(r"\"", '"')
                        )
                else:
                    val = re.sub(r"\s+#.*$", "", val).strip()

                loaded[key] = val
                if overwrite or key not in os.environ:
                    os.environ[key] = val
        return loaded

    @classmethod
    def get(cls, key: str, default: Any = None) -> Any:
        val = os.environ.get(str(key))
        return default if val is None or val == "" else val

    @classmethod
    def int(cls, key: str, default: int = 0) -> int:
        val = cls.get(key)
        return int(default) if val is None else int(val)

    @classmethod
    def float(cls, key: str, default: float = 0.0) -> float:
        val = cls.get(key)
        return float(default) if val is None else float(val)

    @classmethod
    def bool(cls, key: str, default: bool = False) -> bool:
        val = cls.get(key)
        if val is None:
            return bool(default)
        return str(val).strip().lower() in ("1", "true", "yes", "on")

    @classmethod
    def is_production(cls) -> bool:
        """True when `LYN_ENV` or `APP_ENV` is `production` / `prod`."""
        val = (os.environ.get("LYN_ENV") or os.environ.get("APP_ENV") or "").strip().lower()
        return val in ("production", "prod")

    @classmethod
    def require(cls, key: str) -> str:
        val = cls.get(key)
        if val is None:
            raise KeyError(f"Required environment variable {key} is missing")
        return str(val)
