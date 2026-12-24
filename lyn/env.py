"""Zero-dependency `.env` loader and typed environment helpers."""

from __future__ import annotations

import logging
import os
import re
from typing import Any


MASK = "\u2022" * 8


#: Names of an environment where somebody develops or tests, in any case of the letters
DEVELOPMENT = frozenset({"development", "dev", "local", "test", "testing"})

log = logging.getLogger("lyn")


class Env:
    # The notes about unknown names that this process has given already
    _said: set[str] = set()

    # Whether the app that runs here was built for a server (see built)
    _built = False

    # The values read from .env files by load(), for Studio's .env view (the process environment is not in here)
    _loaded: dict[str, str] = {}

    @classmethod
    def load(cls, path: str = ".env", *, overwrite: bool = False) -> dict[str, str]:
        if not path or not os.path.isfile(path):
            return {}

        loaded: dict[str, str] = {}
        with open(path, "r", encoding="utf-8-sig") as fh:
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
    def _stage(cls) -> tuple[str, str] | None:
        """The variable that names the environment (`LYN_ENV`, else `APP_ENV`), and the name."""
        for key in ("LYN_ENV", "APP_ENV"):
            name = (os.environ.get(key) or "").strip()
            if name:
                return key, name
        return None

    @classmethod
    def built(cls, yes: bool) -> None:
        """An app that `lynpy build` compiled is for a server: without a word about where it runs, that is production.
        (Project says so; `lynpy serve` is where one develops, also after a build.)"""
        Env._built = bool(yes)

    @classmethod
    def is_production(cls) -> bool:
        """True when `LYN_ENV`, else `APP_ENV`, names a production deployment.

        A name that isn't one of `development`, `dev`, `local`, `test` and `testing` counts as production too (`staging`,
        or a misspelled `prodution`), and the log says so once. Without either variable it is development, but for an app
        that was built (`lynpy build`).
        """
        stage = cls._stage()
        if stage is None:
            return Env._built
        if stage[1].lower() in DEVELOPMENT:
            return False
        note = cls.unknown_stage()
        if note is not None and note not in cls._said:
            cls._said.add(note)
            log.warning("%s", note)
        return True

    @classmethod
    def unknown_stage(cls) -> str | None:
        """What to tell the developer when this is production only because the name of the environment isn't known."""
        stage = cls._stage()
        if stage is None or stage[1].lower() in DEVELOPMENT | {"production", "prod"}:
            return None
        # (it may come from outside: no control characters, and not a whole file)
        name = re.sub(r"[^\x20-\x7e]+", "?", stage[1][:60])
        return f"{stage[0]}={name} counts as production. Where you develop, write local, development or test"

    @classmethod
    def require(cls, key: str) -> str:
        val = cls.get(key)
        if val is None:
            raise KeyError(f"Required environment variable {key} is missing")
        return str(val)
