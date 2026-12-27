"""Tell a caller on this machine from one that a proxy or web page brings in."""

import ipaddress
import urllib.parse


def _websocket_peer_host(websocket) -> str | None:
    """Peer host from a Starlette (or mock) websocket.

    Starlette's ``websocket.client`` is ``Address(host, port)`` — a namedtuple
    with a ``.host`` field that is also a plain ``(host, port)`` tuple. ASGI
    scope values and some test doubles are just the tuple. Accept both; never
    assume ``.host`` exists.
    """
    client = getattr(websocket, "client", None)
    if client is None:
        return None
    host = getattr(client, "host", None)
    if isinstance(host, str) and host:
        return host
    if isinstance(client, tuple | list) and client:
        first = client[0]
        if isinstance(first, str) and first:
            return first
    return None


def _is_loopback_host(host: str | None) -> bool:
    """Whether a peer host is loopback, including IPv4-mapped IPv6."""
    if host == "localhost":
        return True
    if host is None:
        return False
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    mapped = getattr(address, "ipv4_mapped", None)
    return address.is_loopback or (mapped is not None and mapped.is_loopback)


# Headers in which a proxy or tunnel names the caller. uvicorn reads the first one
# only, and only if the proxy connects over IPv4.
_CALLER_HEADERS = frozenset(
    {"x-forwarded-for", "x-real-ip", "cf-connecting-ip", "forwarded"}
)


def _is_local_client(websocket) -> bool:
    """Whether a client without credentials may call as the operator.

    The peer must be this machine. That is not enough for a proxy or tunnel on
    this machine: it connects from here for all its callers, and names them in a
    header. Nor for a browser: it connects from here for any web page the operator
    has open, and names the page in ``Origin``. All of them must be local.
    """
    if not _is_loopback_host(_websocket_peer_host(websocket)):
        return False
    headers = getattr(websocket, "headers", None) or {}
    for name, value in headers.items():
        if name.lower() in _CALLER_HEADERS and not all(
            _is_loopback_host(host.strip()) for host in value.split(",")
        ):
            return False
    origin = headers.get("origin")
    if origin is None:
        return True
    try:
        return _is_loopback_host(urllib.parse.urlsplit(origin).hostname)
    except ValueError:
        return False
