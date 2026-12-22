"""Network helpers.

Prefer IPv4: on some home networks IPv6 is advertised but unreliable. Measured on one such PC
(2026-12-21): 4 of 10 fresh HTTPS connections to generativelanguage.googleapis.com over IPv6 hung for
10 s and failed with ConnectError, while 10 of 10 over IPv4 connected in ~0.4 s. The TCP connect over
IPv6 succeeds and the stall comes later (TLS), so happy-eyeballs fallbacks never kick in, and anyio
(used by httpx, so by the Gemini SDK) always moves an IPv6 address to the front of the list. Reordering
is therefore not enough: when a host has IPv4 addresses, only those are returned.

``prefer_ipv4()`` installs that filter. A host with no IPv4 address still resolves to its IPv6
addresses, so an IPv6-only network keeps working. SYLVAN_PREFER_IPV4=false turns it off.
"""

from __future__ import annotations

import os
import socket
from typing import Any

_ORIGINAL_GETADDRINFO = socket.getaddrinfo
_installed = False


def _ipv4_first_getaddrinfo(*args: Any, **kwargs: Any) -> list[Any]:
    results = _ORIGINAL_GETADDRINFO(*args, **kwargs)
    try:
        v4 = [r for r in results if r[0] == socket.AF_INET]
        return v4 or results
    except Exception:  # noqa: BLE001 - never break name resolution
        return results


def prefer_ipv4(enabled: bool | None = None) -> bool:
    """Install (or remove) the IPv4-first resolver for this process. Returns whether it is active."""
    global _installed
    if enabled is None:
        enabled = os.getenv("SYLVAN_PREFER_IPV4", "true").strip().lower() not in ("0", "false", "no")
    if enabled and not _installed:
        socket.getaddrinfo = _ipv4_first_getaddrinfo  # type: ignore[assignment]
        _installed = True
    elif not enabled and _installed:
        socket.getaddrinfo = _ORIGINAL_GETADDRINFO  # type: ignore[assignment]
        _installed = False
    return _installed


# Network errors worth one quick retry: the request never reached the model.
TRANSIENT_NETWORK_ERRORS = ("ConnectError", "ConnectTimeout", "ReadTimeout", "RemoteProtocolError",
                            "ServerDisconnected", "ClientConnectorError", "TimeoutError")


def is_transient_network_error(exc: BaseException) -> bool:
    names = {type(exc).__name__} | {c.__name__ for c in type(exc).__mro__}
    if names & set(TRANSIENT_NETWORK_ERRORS):
        return True
    text = str(exc).lower()
    return any(t in text for t in ("server disconnected", "connection reset", "temporarily unavailable", "getaddrinfo failed",
                                    "name resolution"))


# Server-side hiccups (overloaded model, internal error): the same request usually works seconds later.
_TRANSIENT_SERVER_MARKERS = ("500 INTERNAL", "502 ", "503 UNAVAILABLE", "503 ", "504 ", "DEADLINE_EXCEEDED",
                             "OVERLOADED", "UNAVAILABLE", "INTERNAL ERROR")


def is_transient_error(exc: BaseException) -> bool:
    """A network stall or a 5xx from the model service: worth a short wait and a retry."""
    if is_transient_network_error(exc):
        return True
    code = next((c for c in (getattr(exc, n, None) for n in ("code", "status_code", "status")) if isinstance(c, int)), None)
    if isinstance(code, int) and 500 <= code < 600:
        return True
    text = str(exc).upper()
    return any(m in text for m in _TRANSIENT_SERVER_MARKERS)
