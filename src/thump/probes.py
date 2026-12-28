"""Probes other than HTTP: TCP, DNS, TLS expiry, PostgreSQL and Redis.

The URL's scheme picks the kind of probe:

    tcp://host:port               the port accepts a connection
    dns://name                    the name resolves, with this host's resolver
    tls://host[:443][?days=14]    the certificate is trusted and lasts `days` more
    postgres://host[:5432]        PostgreSQL is ready to let clients log in
    redis://host[:6379]           Redis answers PING (rediss:// for TLS)

None of them logs in, so none needs a password and URLs may not carry one.
A PostgreSQL that asks for a password, or a Redis that answers NOAUTH, is up:
it is the same judgement pg_isready makes.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import ssl
import struct
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from functools import lru_cache
from urllib.parse import SplitResult, parse_qsl, urlsplit

import httpx

from thump.reasons import connection_reason

HTTP_SCHEMES = frozenset({"http", "https"})
DEFAULT_PORTS = {"tls": 443, "postgres": 5432, "redis": 6379, "rediss": 6379}
SCHEMES = HTTP_SCHEMES | {"tcp", "dns"} | DEFAULT_PORTS.keys()

DEFAULT_DAYS = 14
MAX_DAYS = 3650
# Longest error message worth reading from a server that may not be PostgreSQL.
MAX_PG_ERROR = 16_384


class ProbeFailed(Exception):
    """The service answered, but not the way a healthy one does."""


def url_error(url: str) -> str | None:
    """What is wrong with a probe's URL, or None if it can be probed."""
    try:
        p = urlsplit(url)
        host, port = p.hostname, p.port
    except ValueError as e:
        return f"url is not valid: {e}"
    if p.scheme not in SCHEMES:
        return f"url must start with one of {', '.join(f'{s}://' for s in sorted(SCHEMES))}"
    if not host:
        return "url must name a host"
    if p.scheme in HTTP_SCHEMES:
        return None
    if "@" in p.netloc:
        return f"{p.scheme} urls must not contain a username or password; the probe does not log in"
    if p.path not in ("", "/") or p.fragment:
        return f"{p.scheme} urls end after the host and port"
    if p.scheme == "tcp" and port is None:
        return "tcp urls need a port, like tcp://10.0.0.5:5432"
    if port == 0:
        return "port must be between 1 and 65535"
    if p.scheme == "dns":
        if port is not None:
            return "dns urls take only a name, like dns://db.internal"
        if _is_ip(host):
            return "dns urls take a name, not an IP address"
    if p.query and p.scheme != "tls":
        return f"{p.scheme} urls end after the host and port"
    if p.scheme == "tls" and _days(p) is None:
        return f"tls urls take only ?days=N, with N from 0 to {MAX_DAYS}"
    return None


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def _days(p: SplitResult) -> int | None:
    """How many days a certificate must still last. None: the query is not valid."""
    if not p.query:
        return DEFAULT_DAYS
    match parse_qsl(p.query, keep_blank_values=True):
        case [("days", n)] if n.isascii() and n.isdecimal() and len(n) <= 4 and int(n) <= MAX_DAYS:
            return int(n)
    return None


async def probe(url: str, timeout: float) -> tuple[bool, str]:
    """Run one probe of a URL that `url_error` accepts. Returns the result and,
    in words, what was found."""
    p = urlsplit(url)
    try:
        async with asyncio.timeout(timeout):
            return True, await _PROBES[p.scheme](p)
    except ProbeFailed as e:
        return False, str(e)
    except TimeoutError:
        return False, f"Timed out: no answer within {timeout:g}s"
    except EOFError:  # asyncio's IncompleteReadError
        return False, "Connection closed without a full answer"
    except (OSError, ExceptionGroup, ValueError) as e:  # ValueError: a name that cannot be looked up at all
        # asyncio reports a server that hangs up during a TLS handshake without any message.
        unnamed = f"Could not connect: {e}" if str(e) else "Connection closed by the server"
        return False, connection_reason(e) or unnamed


@lru_cache(maxsize=1)
def _trusted() -> ssl.SSLContext:
    # The same roots as HTTPS probes, including SSL_CERT_FILE for a private CA.
    return httpx.create_ssl_context()


@asynccontextmanager
async def _connect(
    p: SplitResult, tls: ssl.SSLContext | None = None
) -> AsyncIterator[tuple[asyncio.StreamReader, asyncio.StreamWriter]]:
    # all_errors: a host with several addresses otherwise fails with one merged
    # message that no longer says why.
    reader, writer = await asyncio.open_connection(
        p.hostname, p.port or DEFAULT_PORTS.get(p.scheme), ssl=tls, all_errors=True
    )
    try:
        yield reader, writer
    finally:
        writer.close()


async def _tcp(p: SplitResult) -> str:
    async with _connect(p):
        return "Port accepts connections"


async def _dns(p: SplitResult) -> str:
    found = await asyncio.get_running_loop().getaddrinfo(p.hostname, None, type=socket.SOCK_STREAM)
    return f"Resolves to {', '.join(sorted({str(info[4][0]) for info in found}))}"


async def _tls(p: SplitResult) -> str:
    async with _connect(p, _trusted()) as (_, writer):
        cert = writer.get_extra_info("peercert")
    expires = datetime.fromtimestamp(ssl.cert_time_to_seconds(cert["notAfter"]), timezone.utc)
    left = (expires - datetime.now(timezone.utc)).days
    when = f"{left} day{'' if left == 1 else 's'}, on {expires:%Y-%m-%d}"
    if left < (_days(p) or 0):
        raise ProbeFailed(f"TLS certificate expires in {when}")
    return f"TLS certificate is valid for {when}"


async def _redis(p: SplitResult) -> str:
    async with _connect(p, _trusted() if p.scheme == "rediss" else None) as (reader, writer):
        writer.write(b"PING\r\n")
        try:
            reply = await reader.readline()
        except ValueError:  # no line end within asyncio's buffer limit
            reply = b"?"
    if not reply:
        raise ProbeFailed("Connection closed without an answer")
    if reply == b"+PONG\r\n":
        return "Redis answered PING"
    if not reply.startswith(b"-"):
        raise ProbeFailed("The answer did not come from Redis")
    code = reply[1:].split(maxsplit=1)[0][:40].decode("ascii", "replace") if reply[1:].strip() else "ERR"
    if code == "NOAUTH":
        return "Redis is up and asks for a password"
    raise ProbeFailed(f"Redis answered with an error: {code}")


async def _postgres(p: SplitResult) -> str:
    async with _connect(p) as (reader, writer):
        # Servers that insist on TLS would log a refused login on every probe
        # without it. The certificate is not checked, because nothing secret is
        # sent; tls:// cannot check it either, as PostgreSQL starts in plain text.
        writer.write(struct.pack("!II", 8, 80877103))  # SSLRequest
        answer = await reader.readexactly(1)
        if answer == b"S":
            unchecked = ssl.create_default_context()
            unchecked.check_hostname = False
            unchecked.verify_mode = ssl.CERT_NONE
            await writer.start_tls(unchecked)
        elif answer != b"N":
            raise ProbeFailed("The answer did not come from PostgreSQL")
        startup = struct.pack("!I", 196608) + b"user\0thump\0\0"  # protocol 3.0
        writer.write(struct.pack("!I", len(startup) + 4) + startup)
        kind, size = struct.unpack("!cI", await reader.readexactly(5))
        if kind == b"R":  # it asks for a password, or needs none
            return "PostgreSQL accepts connections"
        if kind != b"E" or not 4 <= size <= MAX_PG_ERROR:
            raise ProbeFailed("The answer did not come from PostgreSQL")
        fields = (await reader.readexactly(size - 4)).decode("utf-8", "replace").split("\0")
    error = {f[0]: f[1:] for f in fields if f}
    # Refusing this user or database takes a server that works. Starting up,
    # shutting down or having no connection left does not let anyone in.
    if error.get("C", "")[:2] in ("28", "3D"):
        return "PostgreSQL accepts connections"
    raise ProbeFailed(f"PostgreSQL refused: {error.get('M', 'no reason given')[:200]}")


_PROBES: dict[str, Callable[[SplitResult], Awaitable[str]]] = {
    "tcp": _tcp,
    "dns": _dns,
    "tls": _tls,
    "redis": _redis,
    "rediss": _redis,
    "postgres": _postgres,
}
