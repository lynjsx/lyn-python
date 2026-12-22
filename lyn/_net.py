"""Client addresses."""

from __future__ import annotations

import ipaddress
from typing import Any, Iterable

# What a reverse proxy or a tunnel adds besides X-Forwarded-*
_FORWARDING_HEADERS = frozenset(
    {"forwarded", "via", "x-real-ip", "x-client-ip", "x-cluster-client-ip", "x-original-host", "x-original-forwarded-for",
     "true-client-ip", "fastly-client-ip", "fly-client-ip", "cf-connecting-ip", "cf-connecting-ipv6", "cf-ray", "cdn-loop"}
)  # fmt: skip


def came_through_proxy(headers: Iterable[str]) -> bool:
    """Whether a request's header names show a reverse proxy or tunnel in between: its visitor can be anywhere, though
    the peer is this machine. What only the developer at this machine may do is refused then."""
    names = (str(h).strip().lower().replace("_", "-") for h in headers)
    return any(n in _FORWARDING_HEADERS or n.startswith("x-forwarded") for n in names)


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
