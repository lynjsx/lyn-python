"""Client addresses."""

from __future__ import annotations

import ipaddress
import re
from typing import Any, Mapping

# Headers in which proxies and tunnels name the address of the visitor they connect for, in the order they are read
_ADDRESS_HEADERS = (
    "x-forwarded-for", "x-real-ip", "cf-connecting-ip", "cf-connecting-ipv6", "true-client-ip", "x-client-ip",
    "x-cluster-client-ip", "fly-client-ip", "fastly-client-ip",
)  # fmt: skip
# Also at the end of a longer name: X-Original-Forwarded-For, X-Vercel-Forwarded-For, X-Envoy-Connecting-IP
_ADDRESS_ENDINGS = ("forwarded-for", "real-ip", "connecting-ip", "connecting-ipv6", "client-ip")
# Of those, the names known to be a proxy's: only they can say that a proxy connects for this computer. Another one
# (X-Acme-Client-IP) can only show that the visitor is elsewhere
_KNOWN_ENDINGS = ("forwarded-for", *_ADDRESS_HEADERS)
# The name the visitor used, from a proxy that asks this server for another one
_NAME_HEADERS = ("x-forwarded-host", "x-original-host")
# Added only by networks that are never on this computer
_CDN_HEADERS = ("cf-ray", "cdn-loop")
_HOP = re.compile(r"(?:\[([^\[\]]+)\]|([^:\[\]]+))(?::[0-9]+)?")
# One `name=value` of a Forwarded header, or only separators at its end
_FORWARDED_PAIR = re.compile(
    r'[ \t;,]*(?:([\w!#$%&\'*+.^`|~-]+)[ \t]*=[ \t]*("(?:[^"\\]|\\.)*"|[^\s;,"\\]+)[ \t]*(?=[;,]|\Z)|\Z)', re.ASCII
)
# A name or an IPv4 address, maybe with a port; or an IPv6 one in brackets
_HOST = re.compile(r"(?:\[([0-9a-f:.]+)\]|([a-z0-9_-][a-z0-9_.-]*))(?::[0-9]*)?")


def is_local_visitor(request: Any) -> bool:
    """Whether a request comes from this computer, for what only the developer may use (Lyn Studio, hot reload, the
    Admin Console without a password, its quick sign-in).

    A connection from 127.0.0.1 isn't enough: a tunnel (ngrok, cloudflared) or a reverse proxy runs on this computer
    too, and connects from 127.0.0.1 for a visitor anywhere. Most say in a header for whom, so that has to be this
    computer as well. Headers only ever make a visitor less local. What passes on no address (`ssh -R`, `ngrok tcp`,
    nginx with only `proxy_pass`) can't be told from a browser here. A connection
    without an address is nobody's."""
    return is_loopback(request.remote_ip) and remote_header(request.headers, through_server=request.through_server) is None


def remote_header(headers: Mapping[str, Any], *, through_server: bool = False) -> str | None:
    """The header, as "name: value", that shows a request to be made for someone elsewhere, or by a proxy that doesn't
    say for whom. None when there is none.

    `through_server`: another server (WSGI, ASGI, Django's) gave the request. Under WSGI X-Forwarded-For and
    X_Forwarded_For are one, so that a visitor's own header, even an empty one, can have replaced the tunnel's; and a
    server set to believe X-Forwarded-For (Uvicorn's `--forwarded-allow-ips`) has made it the address that connected.
    No address is believed then."""
    given: dict[str, list[str]] = {}
    for name, value in headers.items():
        # Servers fold names: X_Forwarded_For and X.Forwarded.For are read as X-Forwarded-For
        key = re.sub(r"[^a-z0-9]", "-", str(name).lower())
        if str(value).strip() or (through_server and key.endswith(_ADDRESS_ENDINGS)):
            given.setdefault(key, []).append(str(value).strip())

    names = [*_ADDRESS_HEADERS, *(n for n in given if n.endswith(_ADDRESS_ENDINGS) and n not in _ADDRESS_HEADERS)]
    said = [(name, value, value.split(",")) for name in names for value in given.get(name, [])]
    named = [(name, value, value.split(",")) for name in _NAME_HEADERS for value in given.get(name, [])]
    for value in given.get("forwarded", []):
        parts = _forwarded(value)
        if parts is None:
            return f"forwarded: {value[:100]}"
        said += [("forwarded", value, [part or "unknown" for part in parts["for"]])] if parts["for"] else []
        named.append(("forwarded", value, parts["host"]))
    for name, value, hops in said:
        if through_server or not all(_is_loopback_hop(hop) for hop in hops):
            return f"{name}: {value[:100]}"
    host = host_name(str(headers.get("host") or ""))
    for name, value, hosts in named:
        if any(h and not is_local_host(h) and (host is None or host_name(h) != host) for h in map(_unquoted, hosts)):
            return f"{name}: {value[:100]}"
    for_whom = any(name == "forwarded" or name.endswith(_KNOWN_ENDINGS) for name, _, _ in said)
    for name, values in given.items():
        by_proxy = name in ("forwarded", "via", *_NAME_HEADERS) or name.startswith("x-forwarded-")
        if name in _CDN_HEADERS or (by_proxy and not for_whom):
            return f"{name}: {values[0][:100]}"
    return None


def _forwarded(value: str) -> dict[str, list[str]] | None:
    """The `for` and `host` values of a Forwarded header (RFC 7239), or None when it doesn't read from end to end: a
    visitor sends its first part and the proxy adds the rest, which text after a value (`for=127.0.0.1 x`), an open
    quote or a `for=` without a separator before it would hide."""
    found: dict[str, list[str]] = {"for": [], "host": []}
    at = 0
    while at < len(value):
        m = _FORWARDED_PAIR.match(value, at)
        if m is None:
            return None
        at = m.end()
        if (m.group(1) or "").lower() in found:
            given = m.group(2)
            found[m.group(1).lower()].append(re.sub(r"\\(.)", r"\1", given[1:-1]).strip() if given[0] == '"' else given)
    return found


def _unquoted(value: str) -> str:
    """Without the white space around it and one pair of quotes. A quote alone stays: that is no address or name."""
    value = value.strip(" \t")
    return value[1:-1].strip(" \t") if len(value) > 1 and value[0] == value[-1] == '"' else value


def _is_loopback_hop(hop: str) -> bool:
    """One address of such a header, maybe in quotes and with a port. Anything else ("unknown", two addresses, a quote
    the visitor left open that swallowed what the proxy added) isn't this computer's; an empty one says nothing."""
    hop = _unquoted(hop)
    m = _HOP.fullmatch(hop)
    address = (m.group(1) or m.group(2)) if m else hop
    return not hop or is_loopback(address)


def is_loopback(value: Any) -> bool:
    """Whether an address is this computer's: 127.0.0.0/8 or ::1, also written ::ffff:127.0.0.1."""
    text = str(value or "").strip().lower()
    if text == "localhost":
        return True
    try:
        addr = ipaddress.ip_address(text)
    except ValueError:
        return False
    mapped = getattr(addr, "ipv4_mapped", None)
    if "%" in text:  # `::1%zone`: no address of this computer has one
        return False
    return addr.is_loopback or bool(mapped is not None and mapped.is_loopback)


def host_name(host: str) -> str | None:
    """The name in a Host header, lowercased, without its port or IPv6 brackets. None when it isn't one from end to end:
    what is left of `localhost:80@evil.test` or `[::1].evil.test` names nothing."""
    text = str(host or "").strip(" \t").lower()
    m = _HOST.fullmatch(text)
    if m is not None and m.group(2):
        return m.group(2)
    try:  # (without brackets: from a list of allowed names)
        ipaddress.IPv6Address(m.group(1) if m is not None else text)
    except ValueError:
        return None
    return m.group(1) if m is not None else text


def is_local_host(host: str) -> bool:
    """Whether a Host header names this computer: localhost, *.localhost or a loopback address, with any port."""
    name = host_name(host)
    return name is not None and (name == "localhost" or name.endswith(".localhost") or is_loopback(name))


def parse_ip(value: Any) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """An address without brackets or zone; an IPv4-mapped IPv6 one as IPv4. None for anything else."""
    try:
        addr = ipaddress.ip_address(str(value).strip().strip("[]").split("%", 1)[0])
    except ValueError:
        return None
    mapped = getattr(addr, "ipv4_mapped", None)
    return mapped if mapped is not None else addr


def rate_limit_address(value: Any) -> str:
    """The address a per-client limit counts under: an IPv6 client's /64 network (one customer has all of its
    addresses, so counting each alone would be no limit), any other address as it is."""
    addr = parse_ip(value)
    if addr is not None and addr.version == 6:
        return str(ipaddress.ip_network((addr, 64), strict=False))
    return str(addr) if addr is not None else str(value)
