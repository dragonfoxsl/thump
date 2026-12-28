"""Real connections on loopback, so the results hold for what asyncio actually raises."""

import asyncio
import socket
import ssl
import struct
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from cryptography.x509.oid import NameOID

from thump import probes
from thump.probes import probe, url_error

Handler = Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]


@pytest.mark.parametrize(
    "url",
    [
        "http://10.0.0.5/health?x=1",
        "https://user:pw@host/",
        "tcp://10.0.0.5:22",
        "tcp://[fd00::1]:22/",
        "dns://db.internal",
        "tls://host",
        "tls://host:8443?days=30",
        "postgres://db.internal",
        "redis://cache:6380",
        "rediss://cache",
    ],
)
def test_urls_that_can_be_probed(url: str) -> None:
    assert url_error(url) is None


@pytest.mark.parametrize(
    ("url", "says"),
    [
        ("ftp://host", "must start with"),
        ("host:22", "must start with"),
        ("http://[bad", "not valid"),
        ("tcp://host:99999", "not valid"),
        ("https:///path", "name a host"),
        ("tcp://host", "need a port"),
        ("tcp://host:0", "between 1 and 65535"),
        ("tcp://host:22/path", "end after"),
        ("redis://host/0?x=1", "end after"),
        ("postgres://host?sslmode=require", "end after"),
        ("postgres://user:secret@host/db", "must not contain a username or password"),
        ("dns://db.internal:53", "only a name"),
        ("dns://10.0.0.5", "not an IP address"),
        ("tls://host?days=soon", "days=N"),
        ("tls://host?days=9999", "days=N"),
        ("tls://host?days=1&days=2", "days=N"),
    ],
)
def test_urls_that_cannot(url: str, says: str) -> None:
    problem = url_error(url)
    assert problem is not None and says in problem and "secret" not in problem


@asynccontextmanager
async def serving(handler: Handler, tls: ssl.SSLContext | None = None) -> AsyncIterator[str]:
    async with await asyncio.start_server(handler, "127.0.0.1", 0, ssl=tls) as server:
        yield f"127.0.0.1:{server.sockets[0].getsockname()[1]}"


def says(reply: bytes) -> Handler:
    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readline()
        writer.write(reply)
        writer.close()

    return handler


async def hangs(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    await reader.read()
    writer.close()


def closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


async def test_tcp() -> None:
    async with serving(hangs) as at:
        assert await probe(f"tcp://{at}", 2) == (True, "Port accepts connections")
    for scheme in ("tcp", "tls", "redis", "postgres"):
        assert await probe(f"{scheme}://127.0.0.1:{closed_port()}", 2) == (False, "Connection refused")


async def test_a_host_with_several_addresses_still_says_why(monkeypatch: pytest.MonkeyPatch) -> None:
    async def both(*_: object, **__: object) -> list[object]:
        port = closed_port()
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in ("127.0.0.1", "127.0.0.2")]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", both)
    assert await probe("tcp://twice.internal:1", 2) == (False, "Connection refused")


async def test_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    ok, detail = await probe("dns://localhost", 2)
    assert ok and detail.startswith("Resolves to ")

    async def unknown(*_: object, **__: object) -> None:
        raise socket.gaierror(-2, "Name or service not known")

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", unknown)
    assert await probe("dns://nope.internal", 2) == (False, "DNS lookup failed: Name or service not known")


async def test_a_name_that_cannot_be_encoded_is_a_failure() -> None:
    ok, detail = await probe(f"dns://{'a' * 70}.internal", 2)
    assert not ok and detail


@pytest.mark.parametrize(
    ("reply", "result"),
    [
        (b"+PONG\r\n", (True, "Redis answered PING")),
        (b"-NOAUTH Authentication required.\r\n", (True, "Redis is up and asks for a password")),
        (b"-LOADING Redis is loading the dataset\r\n", (False, "Redis answered with an error: LOADING")),
        (b"-\r\n", (False, "Redis answered with an error: ERR")),
        (b"HTTP/1.1 400 Bad Request\r\n", (False, "The answer did not come from Redis")),
        (b"x" * 100_000, (False, "The answer did not come from Redis")),
        (b"", (False, "Connection closed without an answer")),
    ],
)
async def test_redis(reply: bytes, result: tuple[bool, str]) -> None:
    async with serving(says(reply)) as at:
        assert await probe(f"redis://{at}", 2) == result


@pytest.mark.parametrize("scheme", ["redis", "postgres"])
async def test_a_server_that_accepts_but_never_answers_is_down(scheme: str) -> None:
    async with serving(hangs) as at:
        assert await probe(f"{scheme}://{at}", 0.1) == (False, "Timed out: no answer within 0.1s")


def pg_error(code: str, message: str) -> bytes:
    body = f"SFATAL\0C{code}\0M{message}\0\0".encode()
    return b"E" + struct.pack("!I", len(body) + 4) + body


def postgres(reply: bytes, tls: ssl.SSLContext | None = None) -> Handler:
    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        assert await reader.readexactly(8) == struct.pack("!II", 8, 80877103)
        writer.write(b"S" if tls else b"N")
        if tls:
            await writer.start_tls(tls)
        (size,) = struct.unpack("!I", await reader.readexactly(4))
        assert b"user\0" in await reader.readexactly(size - 4)
        writer.write(reply)
        writer.close()

    return handler


ASKS_FOR_PASSWORD = b"R" + struct.pack("!II", 8, 3)


@pytest.mark.parametrize(
    ("reply", "result"),
    [
        (ASKS_FOR_PASSWORD, (True, "PostgreSQL accepts connections")),
        (pg_error("28000", 'role "thump" does not exist'), (True, "PostgreSQL accepts connections")),
        (
            pg_error("57P03", "the database system is starting up"),
            (False, "PostgreSQL refused: the database system is starting up"),
        ),
        (
            pg_error("53300", "sorry, too many clients already"),
            (False, "PostgreSQL refused: sorry, too many clients already"),
        ),
        (b"HTTP/1.1 400", (False, "The answer did not come from PostgreSQL")),
        (b"E\xff\xff\xff\xff", (False, "The answer did not come from PostgreSQL")),
        (b"R", (False, "Connection closed without a full answer")),
    ],
)
async def test_postgres(reply: bytes, result: tuple[bool, str]) -> None:
    async with serving(postgres(reply)) as at:
        assert await probe(f"postgres://{at}", 2) == result


async def test_something_else_on_the_postgres_port() -> None:
    async def http(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.read(8)
        writer.write(b"HTTP/1.1 400 Bad Request\r\n\r\n")
        writer.close()

    async with serving(http) as at:
        assert await probe(f"postgres://{at}", 2) == (False, "The answer did not come from PostgreSQL")


# TLS -------------------------------------------------------------------------


@pytest.fixture
def server_tls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[timedelta], ssl.SSLContext]:
    """A server context whose certificate, valid that much longer, the probe trusts."""

    def make(lasts: timedelta) -> ssl.SSLContext:
        now = datetime.now(timezone.utc)
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "thump test")])
        public = key.public_key()
        cert = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(public)
            .serial_number(1)
            .not_valid_before(now - timedelta(days=400))
            .not_valid_after(now + lasts)
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(public), critical=False)
            .sign(key, hashes.SHA256())
        )
        pem = tmp_path / "server.pem"
        pem.write_bytes(
            key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()) + cert.public_bytes(Encoding.PEM)
        )
        server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server.load_cert_chain(pem)
        trusting = ssl.create_default_context(cafile=str(pem))
        monkeypatch.setattr(probes, "_trusted", lambda: trusting)
        return server

    return make


async def test_tls_expiry(server_tls: Callable[[timedelta], ssl.SSLContext]) -> None:
    async with serving(hangs, server_tls(timedelta(days=20, hours=1))) as at:
        at = at.replace("127.0.0.1", "localhost")
        ok, detail = await probe(f"tls://{at}", 2)
        assert ok and detail.startswith("TLS certificate is valid for 20 days, on ")
        ok, detail = await probe(f"tls://{at}?days=21", 2)
        assert not ok and detail.startswith("TLS certificate expires in 20 days, on ")


async def test_tls_rejects_expired_wrong_name_and_untrusted(
    server_tls: Callable[[timedelta], ssl.SSLContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async with serving(hangs, server_tls(-timedelta(days=1))) as at:
        assert await probe(f"tls://{at.replace('127.0.0.1', 'localhost')}?days=0", 2) == (
            False,
            "TLS certificate rejected: certificate has expired",
        )
    async with serving(hangs, server_tls(timedelta(days=90))) as at:
        ok, detail = await probe(f"tls://{at}", 2)
        assert not ok and "IP address mismatch" in detail
        monkeypatch.setattr(probes, "_trusted", httpx.create_ssl_context)
        ok, detail = await probe(f"tls://{at.replace('127.0.0.1', 'localhost')}", 2)
        assert not ok and "self-signed certificate" in detail


async def test_tls_to_a_server_that_hangs_up() -> None:
    async with serving(says(b"")) as at:
        ok, detail = await probe(f"tls://{at}", 2)
        assert not ok and detail in ("Connection closed by the server", "Connection reset")


async def test_redis_and_postgres_over_tls(server_tls: Callable[[timedelta], ssl.SSLContext]) -> None:
    tls = server_tls(timedelta(days=90))
    async with serving(says(b"+PONG\r\n"), tls) as at:
        assert await probe(f"rediss://{at.replace('127.0.0.1', 'localhost')}", 2) == (True, "Redis answered PING")
    async with serving(postgres(ASKS_FOR_PASSWORD, tls)) as at:
        assert await probe(f"postgres://{at}", 2) == (True, "PostgreSQL accepts connections")
