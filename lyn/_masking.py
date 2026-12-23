"""Texts of any origin made fit for Lyn Studio: valid, cut without half a character at the end, and without the secrets
that the message of an error can repeat (a driver's says the address it was given, password included).

`message()` is the one way an error gets into an answer of Studio's or into what Studio keeps.
"""

from __future__ import annotations

import functools
import os
import re
from urllib.parse import quote, unquote

from .env import MASK, Env

_SECRET_ENV_RE = re.compile(
    r"SECRET|TOKEN|PASS|PWD|KEY|CREDENTIAL|AUTH|PRIVATE|DSN|WEBHOOK|URL|URI|SALT|SIGNATURE|CERT|COOKIE|SESSION", re.IGNORECASE
)
# The names of settings whose value is a secret whatever it looks like
_ALWAYS_SECRET_RE = re.compile(r"SECRET|TOKEN|PASS|PRIVATE|CREDENTIAL", re.IGNORECASE)
# What a setting with another such name (SESSION_DRIVER, AUTH_ENABLED, APP_URL) mostly is: a choice, a number, or an address
# without anything secret in it. In the text of an error it is an ordinary word
_NO_SECRET_RE = re.compile(
    r"\d+|true|false|yes|no|on|off|null|none|files?|redis|database|memory|array|cookie|local|localhost|sync|session|token|log|smtp|test|testing"
    r"|development|production|staging|(?:https?|wss?|redis|postgres(?:ql)?|mysql)://[\w.-]+(?::\d+)?/?",
    re.IGNORECASE,
)
# What a shell sets to a path, not to a secret, whatever the name looks like
_PATHS = frozenset({"PWD", "OLDPWD", "SSH_AUTH_SOCK"})
# The names of fields, columns, headers and parameters that hold secrets, without what separates their words
_SECRET_NAMES = ("password", "passwd", "pwd", "passphrase", "secret", "token", "apikey", "privatekey", "creditcard", "cardnumber", "cvv", "cvc",
                 "credential", "csrf", "signature", "authorization")  # fmt: skip
# (short ones, which are in other words too: not className, hotpink)
_SHORT_SECRET_NAME_RE = re.compile(r"(?:^|[^A-Za-z]|[a-z](?=[OS]))(?:otp|ssn|Otp|Ssn|OTP|SSN)(?![a-z])")
_SECRET_HEADERS = frozenset({"cookie", "set-cookie", "authorization", "proxy-authorization", "x-csrf-token", "x-api-key"})
_QUERY_VALUE_RE = re.compile(r"(?P<before>(?:^|[?&;#\s])(?P<name>[^=&?;#\s\"<>]{1,200})=)(?P<value>[^&;#\s\"<>]+)")
_IN_ADDRESS_RE = re.compile(r"(?P<before>[?&;#](?P<name>[^=&;?#\s\"<>]{1,200})=)(?P<value>[^&;#\s\"'<>]+)")
_NAME_IN_ADDRESS_RE = re.compile(r"[?&;#]([^=&;?#\s\"<>]{1,200})=(?=[^&;#\s\"'<>])")
# How often the value of a query is decoded to see what it says
_DECODED = 4
_TOKEN_RE = re.compile(r"\$(?:2[abxy]|argon2id?)\$[^\s\"'<>&]+|\bpbkdf2\$[^\s\"'<>&]+|\beyJ[\w-]+\.[\w-]+\.[\w-]*")
CHARACTERS = 1000
# More of a message than this isn't even looked at
_LOOKED_AT = 64 * 1024

_SURROGATE_RE = re.compile("[\ud800-\udfff]")
_WORD_WITH_ADDRESS_RE = re.compile(r"\S+")
_SCHEME_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]{0,30}://")
_PASSWORD_RE = re.compile(r"""\b(password|passwd|pwd)(\s*=\s*)(?:"[^"]*"?|'[^']*'?|[^\s;,&)]+)""", re.IGNORECASE)
_SQL_PASSWORD_RE = re.compile(r"""\b(password|passwd|pwd)(["`\]]?\s*=\s*)'[^']*(?:''[^']*)*'?""", re.IGNORECASE)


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


def is_secret_setting(name: str) -> bool:
    """Whether the value of an environment variable of this name is one to hide."""
    return name not in _PATHS and _SECRET_ENV_RE.search(name) is not None


@functools.lru_cache(maxsize=2048)
def is_secret_name(name: str) -> bool:
    """Whether a field, column, header or parameter of this name holds a secret: cardNumber, card_number, card-number."""
    low = re.sub(r"[\W_]", "", name.lower())
    return any(part in low for part in _SECRET_NAMES) or _SHORT_SECRET_NAME_RE.search(name) is not None


def header(name: str, value: str) -> str:
    """The value of a header, or MASK for one that is a secret."""
    if name.lower() in _SECRET_HEADERS or is_secret_name(name):
        return MASK
    return addresses(fields(value))  # Referer, Link and Location have addresses in them


def fields(text: str) -> str:
    """`text` without the values of secret names in a query, a fragment or a form: /reset?token=, #access_token=."""
    if "=" not in text:
        return text
    return _QUERY_VALUE_RE.sub(lambda m: m["before"] + (MASK if is_secret_name(unquote(m["name"])) else field(m["value"])), text)


def address(text: str) -> str:
    """`text` without the values of secret names in the query or fragment of an address. (`token=x` alone, as code and prose
    have it, stays.)"""
    if "=" not in text:
        return text
    return _IN_ADDRESS_RE.sub(lambda m: m["before"] + MASK if is_secret_name(unquote(m["name"])) or holds_secret(m["value"]) else m[0], text)


def field(value: str) -> str:
    """The value of a field that can be an address, without what is secret in it: next=/reset?token=abc."""
    shown = address(value)
    return MASK if shown == value and holds_secret(value) else shown


def holds_secret(value: str) -> bool:
    """Whether a value is an address with a secret in its own query or fragment, however often it is encoded."""
    for _ in range(_DECODED):
        if any(is_secret_name(unquote(name)) for name in _NAME_IN_ADDRESS_RE.findall(value)):
            return True
        plain = unquote(value) if "%" in value else value
        if plain == value:
            return False
        value = plain
    return True  # (encoded more often than any program does: what it says isn't known)


def tokens(text: str) -> str:
    """`text` without what is a secret wherever it is: hashes of passwords, and signed tokens (JWT)."""
    return _TOKEN_RE.sub(MASK, text)


def _is_in_messages(name: str, value: str) -> bool:
    """Whether the value of this setting is to be taken out of messages: not a folder, which is in the message of each error
    in one of its files, nor an ordinary word."""
    if len(value) < 4 or not is_secret_setting(name):  # (a shorter one is in every text)
        return False
    if os.path.isabs(value) and os.path.isdir(value):
        return False
    return _ALWAYS_SECRET_RE.search(name) is not None or _NO_SECRET_RE.fullmatch(value) is None


def secrets(text: str, *, sql: bool = False) -> str:
    """`text` without the user and password of an address (also one that can't be parsed, or without a scheme), the values of
    `password=` and the like, and the values of secret settings of a .env file."""
    text = valid(text)
    known = {v for k in Env.loaded_keys() if _is_in_messages(k, v := Env.loaded(k) or "")}
    known |= {quote(v, safe="") for v in known}
    for value in sorted(known, key=len, reverse=True):
        text = text.replace(value, MASK)
    if "@" in text:
        text = _WORD_WITH_ADDRESS_RE.sub(lambda m: _without_user(m, bare=True), text)
    # (in a statement `password = ?` and `password = lower(name)` say no password)
    return (_SQL_PASSWORD_RE if sql else _PASSWORD_RE).sub(lambda m: m.group(1) + m.group(2) + MASK, text)


def addresses(text: str) -> str:
    """`text` without the user and password of the addresses with a scheme in it: for what isn't a message, such as the JSON
    of a page, where a word with a colon and an @ is mostly something else."""
    return _WORD_WITH_ADDRESS_RE.sub(_without_user, text) if "://" in text and "@" in text else text


def _without_user(word: re.Match[str], *, bare: bool = False) -> str:
    # Up to the last @ of the word: S3cr/et@1 is a password somebody has
    text = word.group(0)
    end = text.rfind("@")
    scheme = _SCHEME_RE.search(text, 0, end) if end > 0 else None
    if scheme is not None:
        return text[: scheme.end()] + MASK + text[end:]
    # app:secret@host, as many clients are given it. ann@x.example has no password, and stays
    colon = text.find(":", 0, end) if bare and end > 0 else -1
    while colon >= 0:
        # Not the colon right before the @ (npm:@scope), nor the one after a name in quotes: {"to":"ann@x.example"}
        if colon != end - 1 and not _quote_ends(text[max(0, colon - 8) : colon]):
            user = colon
            while user > 0 and text[user - 1] not in "\"'`(<[{=,;":
                user -= 1
            return text[:user] + MASK + text[end:]
        colon = text.find(":", colon + 1, end)
    return text


def _quote_ends(text: str) -> bool:
    """Whether `text` ends with a quote that closes: one at the start, or after a sign (dsn=':secret@host'), opens."""
    name = text.rstrip("\"'\\")  # (also \", in JSON that is a text of other JSON)
    return text.endswith(('"', "'")) and name != "" and name[-1] not in "(<[{=,;:`"


def message(error: object) -> str:
    """What Studio shows or keeps of an error: at most 1,000 characters, without secrets."""
    text = str(error)
    return cut(secrets(address(text if len(text) <= _LOOKED_AT else text[:_LOOKED_AT])))
