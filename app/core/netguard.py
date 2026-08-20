"""Which network addresses this service is willing to talk to.

Split out from the HTTP client because it is policy, not transport: it is
about what a URL is allowed to point at, and it is worth reading and testing
on its own.

The threat is SSRF. A collector fetches URLs an operator configured and that
remote servers redirect, so without this the service is a proxy into the
container network, the loopback database and the cloud metadata endpoint.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket

ALLOWED_SCHEMES = frozenset({"http", "https"})


class BlockedAddressError(Exception):
    """A host or address this service refuses to connect to."""


def is_public_address(host: str) -> bool:
    """True when a literal IP is routable on the public internet.

    ``is_global`` alone is not enough -- NAT64 (``64:ff9b::/96``) reports
    itself as global -- and the explicit checks alone are not enough either:
    carrier-grade NAT space (``100.64.0.0/10``), which Tailscale and some
    Kubernetes networks use, is neither private nor reserved. Both are needed.
    """
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return True  # not a literal address; resolution decides
    return address.is_global and not (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_reserved
        or address.is_multicast
        or address.is_unspecified
    )


def is_literal_address(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


async def resolve(host: str) -> list[str]:
    """Resolve a hostname to every address it currently answers with.

    Raises ``OSError``; the caller decides how that maps onto its own error
    vocabulary, and owns the timeout (``getaddrinfo`` runs in a thread and has
    no cancellation of its own worth relying on).
    """
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    addresses = [str(info[4][0]) for info in infos]
    if not addresses:
        raise OSError(f"no addresses for {host!r}")
    # Order-preserving de-duplication: one host often has the same address
    # listed once per socket type.
    return list(dict.fromkeys(addresses))
