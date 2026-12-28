"""Say in plain words why a probe got no response.

httpx reports a refused connection as "All connection attempts failed" and a
read timeout with no message at all. The cause is further down the exception
chain, so look for it there.
"""

from __future__ import annotations

import errno
import socket
import ssl
from collections.abc import Iterator

import httpx

_ERRNO = {
    errno.ECONNREFUSED: "Connection refused",
    errno.ECONNRESET: "Connection reset",
    errno.EHOSTUNREACH: "No route to host",
    errno.ENETUNREACH: "Network unreachable",
}


def _causes(exc: BaseException) -> Iterator[BaseException]:
    """`exc` and everything that led to it, outermost first. A host with several
    addresses fails with a group that holds one error per address."""
    todo, seen = [exc], set[int]()
    while todo:
        e = todo.pop(0)
        if id(e) in seen:
            continue
        seen.add(id(e))
        yield e
        if isinstance(e, BaseExceptionGroup):
            todo.extend(e.exceptions)
        if (cause := e.__cause__ or e.__context__) is not None:
            todo.append(cause)


def connection_reason(exc: BaseException) -> str | None:
    """Why a connection failed, if anything in `exc` says so."""
    for e in _causes(exc):
        if isinstance(e, ssl.SSLCertVerificationError):
            return f"TLS certificate rejected: {e.verify_message}"
        if isinstance(e, ssl.SSLError):
            return f"TLS handshake failed: {e.reason or e}"
        if isinstance(e, socket.gaierror):
            return f"DNS lookup failed: {e.strerror}"
        if isinstance(e, OSError) and e.errno in _ERRNO:
            return _ERRNO[e.errno]
    return None


def failure_reason(exc: httpx.HTTPError | httpx.InvalidURL, timeout: float) -> str:
    if isinstance(exc, httpx.ConnectTimeout):
        return f"Timed out connecting after {timeout:g}s"
    if isinstance(exc, httpx.PoolTimeout):
        return "Not sent: too many other probes are still waiting"
    if isinstance(exc, httpx.TimeoutException):
        return f"Timed out: no response within {timeout:g}s"
    if isinstance(exc, httpx.InvalidURL):
        return f"Invalid URL: {exc}"

    if (reason := connection_reason(exc)) is not None:
        return reason

    message = str(exc)
    if message.startswith("Server disconnected"):
        return "Connection closed without a response"
    label = "Could not connect" if isinstance(exc, httpx.ConnectError) else type(exc).__name__
    return f"{label}: {message}" if message else label
