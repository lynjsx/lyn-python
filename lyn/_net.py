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
# Also at the end of a longer name: X-Original-Forwarded-For, X-Vercel-Forwarded-For
_ADDRESS_ENDINGS = ("forwarded-for", *_ADDRESS_HEADERS)
# The name the visitor used, from a proxy that asks this server for another one
_NAME_HEADERS = ("x-forwarded-host", "x-original-host")
# Added only by networks that are never on this computer
_CDN_HEADERS = ("cf-ray", "cdn-loop")
_HOP = re.compile(r"(?:\[([^\[\]]+)\]|([^:\[\]]+))(?::[0-9]+)?")
# Each for= up to the next separator: what follows an address (`for=127.0.0.1 for=203.0.113.9`, `for="127.0.0.1"x`)
# belongs to it, and makes it one that can't be read
_FORWARDED_FOR = re.compile(r'(?:^|[;,])\s*for\s*=\s*((?:"[^"]*")?[^;,]*)', re.IGNORECASE)


def is_local_visitor(request: Any, peer: str | None = None) -> bool:
    """Whether a request comes from this computer, for what only the developer may use (Lyn Studio, hot reload, the
    Admin Console without a password, its quick sign-in).

    A connection from 127.0.0.1 isn't enough: a tunnel (ngrok, cloudflared) or a reverse proxy runs on this computer
    too, and connects from 127.0.0.1 for a visitor anywhere. Most say in a header for whom, so that has to be this
    computer as well. Headers only ever make a visitor less local. What passes on no address (`ssh -R`, `ngrok tcp`,
    nginx with only `proxy_pass`) can't be told from a browser here.

    `peer`: the address that connected, when that isn't `request.remote_ip`. Without an address nobody is local."""
    connected = request.remote_ip if peer is None else peer
    return is_loopback(connected) and remote_header(request.headers, through_server=request.through_server) is None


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
    said += [("forwarded", value, hops) for value in given.get("forwarded", []) if (hops := _FORWARDED_FOR.findall(value))]
    for name, value, hops in said:
        if through_server or not all(_is_loopback_hop(hop) for hop in hops):
            return f"{name}: {value[:100]}"
    host = host_name(str(headers.get("host") or ""))
    for name in _NAME_HEADERS:
        for value in given.get(name, []):
            if any(n and not is_local_host(n) and host_name(n) != host for n in (v.strip(' \t"') for v in value.split(","))):
                return f"{name}: {value[:100]}"
    for name, values in given.items():
        by_proxy = name in ("forwarded", "via", *_NAME_HEADERS) or name.startswith("x-forwarded-")
        if name in _CDN_HEADERS or (by_proxy and not said):
            return f"{name}: {values[0][:100]}"
    return None


def _is_loopback_hop(hop: str) -> bool:
    """One address of such a header, maybe in quotes and with a port. Anything else ("unknown", two addresses, a quote
    the visitor left open that swallowed what the proxy added) isn't this computer's; an empty one says nothing."""
    hop = hop.strip()
    if len(hop) > 1 and hop[0] == hop[-1] == '"':
        hop = hop[1:-1].strip()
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
    """The name in a Host header, lowercased, without its port or IPv6 brackets."""
    h = str(host or "").strip().lower()
    if h.startswith("["):
        end = h.find("]")
        return h[1:end] if end > 1 and re.fullmatch(r"(?::[0-9]*)?", h[end + 1 :]) else None
    if h.count(":") == 1:
        h = h.split(":", 1)[0]
    return h or None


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
