"""Real failures on loopback, so the reasons hold for what httpx actually raises."""

import asyncio
import errno
import socket
import ssl

import httpx
import pytest

from thump.reasons import failure_reason


async def reason_for(url: str) -> str:
    async with httpx.AsyncClient(trust_env=False) as client:
        with pytest.raises((httpx.HTTPError, httpx.InvalidURL)) as caught:
            await client.get(url, timeout=0.2)
    return failure_reason(caught.value, 0.2)


def closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


async def test_refused_connection():
    assert await reason_for(f"http://127.0.0.1:{closed_port()}/") == "Connection refused"


async def test_no_response_closed_connection_and_tls_to_a_plain_port():
    async def hang(reader, writer):
        await reader.read()
        writer.close()

    async def close(reader, writer):
        writer.close()

    async def plain(reader, writer):
        writer.write(b"HTTP/1.1 400 Bad Request\r\n\r\n")
        writer.close()

    async def against(handler, scheme="http"):
        async with await asyncio.start_server(handler, "127.0.0.1", 0) as server:
            return await reason_for(f"{scheme}://127.0.0.1:{server.sockets[0].getsockname()[1]}/")

    assert await against(hang) == "Timed out: no response within 0.2s"
    assert await against(close) == "Connection closed without a response"
    assert (await against(plain, "https")).startswith("TLS handshake failed: ")


def raised_from(cause: BaseException) -> httpx.ConnectError:
    exc = httpx.ConnectError("All connection attempts failed")
    exc.__cause__ = cause
    return exc


def test_causes_that_need_a_network_to_happen():
    untrusted = ssl.SSLCertVerificationError(1, "certificate verify failed")
    untrusted.verify_message = "certificate has expired"
    per_address = OSError("All connection attempts failed")
    per_address.__cause__ = ExceptionGroup(
        "multiple", [OSError(errno.EHOSTUNREACH, "x"), OSError(errno.ECONNREFUSED, "x")]
    )
    for exc, reason in [
        (raised_from(untrusted), "TLS certificate rejected: certificate has expired"),
        (raised_from(socket.gaierror(-2, "Name or service not known")), "DNS lookup failed: Name or service not known"),
        (raised_from(per_address), "No route to host"),
        (raised_from(OSError(errno.ENETUNREACH, "x")), "Network unreachable"),
        (httpx.ConnectTimeout(""), "Timed out connecting after 5s"),
        (httpx.PoolTimeout(""), "Not sent: too many other probes are still waiting"),
        (httpx.InvalidURL("bad port"), "Invalid URL: bad port"),
        (httpx.ConnectError("odd"), "Could not connect: odd"),
        (httpx.ReadError(""), "ReadError"),
    ]:
        assert failure_reason(exc, 5.0) == reason
