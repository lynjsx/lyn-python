"""Texts of any origin made fit for Lyn Studio: valid, cut without half a character at the end, and without the secrets
that the message of an error can repeat (a driver's says the address it was given, password included).

`message()` is the one way an error gets into an answer of Studio's or into what Studio keeps.
"""

from __future__ import annotations

import re
from urllib.parse import quote

from .env import MASK, Env

SECRET_ENV_RE = re.compile(
    r"(?:SECRET|TOKEN|PASS|PWD|KEY|CREDENTIAL|AUTH|PRIVATE|DSN|URL|URI|SALT|SIGNATURE|CERT|COOKIE|SESSION)",
    re.IGNORECASE,
)
CHARACTERS = 1000
# More of a message than this isn't even looked at
_LOOKED_AT = 64 * 1024

_SURROGATE_RE = re.compile("[\ud800-\udfff]")
_WORD_WITH_ADDRESS_RE = re.compile(r"\S+")
_SCHEME_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]{0,30}://")
_PASSWORD_RE = re.compile(r"""\b(password|passwd|pwd)(\s*=\s*)(?:"[^"]*"?|'[^']*'?|[^\s;,&)]+)""", re.IGNORECASE)


def valid(text: str) -> str:
    """`text` as something that can be written as UTF-8: a lone surrogate (what `errors="surrogateescape"` makes of
    a byte that isn't) becomes the replacement character."""
    return _SURROGATE_RE.sub("\ufffd", text)


def start(text: str, most: int) -> tuple[str, bool]:
    """The start of `text`, at most `most` bytes of UTF-8 and then `…` when there was more, and whether there was. The
    rest is never looked at: a mail of many megabytes costs no more memory than what is kept of it."""
    raw = valid(text[: most + 1]).encode("utf-8")
    if len(raw) <= most:
        return raw.decode("utf-8"), False
    return raw[:most].decode("utf-8", "ignore") + "…", True


def cut(text: str, characters: int = CHARACTERS) -> str:
    """At most `characters` of a text, then `…` when there was more."""
    return valid(text if len(text) <= characters else text[:characters] + "…")


def secrets(text: str) -> str:
    """`text` without the user and password of an address (also one that can't be parsed), the values of `password=` and
    the like, and the values of secret settings of a .env file."""
    text = valid(text)
    known = {v for k in Env.loaded_keys() if SECRET_ENV_RE.search(k) and len(v := Env.loaded(k) or "") >= 4}
    known |= {quote(v, safe="") for v in known}
    for value in sorted(known, key=len, reverse=True):
        text = text.replace(value, MASK)
    return _PASSWORD_RE.sub(lambda m: m.group(1) + m.group(2) + MASK, addresses(text))


def addresses(text: str) -> str:
    """`text` without the user and password of the addresses in it."""
    return _WORD_WITH_ADDRESS_RE.sub(_without_user, text) if "://" in text and "@" in text else text


def _without_user(word: re.Match[str]) -> str:
    # Up to the last @ of the word: S3cr/et@1 is a password somebody has
    text = word.group(0)
    end = text.rfind("@")
    scheme = _SCHEME_RE.search(text, 0, end) if end > 0 else None
    return text if scheme is None else text[: scheme.end()] + MASK + text[end:]


def message(error: object) -> str:
    """What Studio shows or keeps of an error: at most 1,000 characters, without secrets."""
    text = str(error)
    return cut(secrets(text if len(text) <= _LOOKED_AT else text[:_LOOKED_AT]))
