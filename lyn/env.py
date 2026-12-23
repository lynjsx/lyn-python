"""Zero-dependency `.env` loader and typed environment helpers."""

from __future__ import annotations

import os
import re
from typing import Any


MASK = "\u2022" * 8


class Env:
    # The values read from .env files by load(), for Studio's .env view (the process environment is not in here)
    _loaded: dict[str, str] = {}

    @classmethod
    def load(cls, path: str = ".env", *, overwrite: bool = False) -> dict[str, str]:
        if not path or not os.path.isfile(path):
            return {}

        loaded: dict[str, str] = {}
        with open(path, "r", encoding="utf-8-sig") as fh:  # (a byte order mark is no part of the first name)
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
                # (a comment may follow the closing quote: APP_ENV="production" # live)
                whole = re.fullmatch(r"""("(?:\\.|[^"\\])*"|'[^']*')(?:\s+#.*)?""", val)
                if whole is not None:
                    val = whole[1]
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
                Env._loaded[key] = val
                if overwrite or key not in os.environ:
                    os.environ[key] = val
        return loaded

    @classmethod
    def loaded(cls, key: str) -> str | None:
        """A value loaded from a .env file by load() (not the process environment), or None."""
        return Env._loaded.get(str(key)) if key else None

    @classmethod
    def loaded_keys(cls) -> list[str]:
        """The keys loaded from .env files by load(), sorted."""
        return sorted(Env._loaded)

    @classmethod
    def reset_loaded(cls) -> None:
        """Forgets what load() read (for tests); os.environ is left as it is."""
        Env._loaded.clear()

    @staticmethod
    def mask_middle(value: str) -> str:
        """Hides the middle of a value, keeping a few characters at each end so two values can be told apart.

        Under 8 characters it is hidden whole, 8-15 keep 2 at each end, 16 or more keep 4 (by character, so a
        multibyte character is never cut in half).
        """
        s = str(value or "")
        if len(s) < 8:
            return MASK
        keep = 4 if len(s) >= 16 else 2
        return s[:keep] + MASK + s[-keep:]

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
