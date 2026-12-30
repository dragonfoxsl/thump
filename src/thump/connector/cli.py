"""`thump connector`: thump's own Scheduler, reporting to Thump Cloud.

    python -m thump.connector enroll --cloud URL --token TOKEN --identity FILE
    python -m thump.connector run    --cloud URL --identity FILE [--allow HOST_OR_CIDR ...]
    python -m thump.connector up     --cloud URL --identity FILE --token TOKEN

`enroll` creates a key pair on this host and registers only the public key.
`run` pulls the check list, probes, and sends signed results. `up` enrolls if
the identity file does not exist yet, then runs.

`--allow` (repeatable, or THUMP_CONNECTOR_ALLOW, comma-separated) limits which
hosts this connector will ever probe, whatever Cloud asks for: a hostname, an
IP, or a CIDR. Without it, every check Cloud sends is probed, except link-local
and cloud metadata addresses. A check that is refused is reported as failed, so
it cannot look healthy or wait for a result forever.

An HTTP check sends GET, HEAD or OPTIONS. `--allow-post` (or
THUMP_CONNECTOR_ALLOW_POST=1) lets checks send POST too. That takes a decision on
this host, because a POST can change things. `--logins FILE` (or
THUMP_CONNECTOR_LOGINS) names the logins that checks may use: see logins.py.

`--cloud` must be https://. For a Cloud on this same machine http:// works too;
anywhere else it needs `--insecure-http` (or THUMP_INSECURE_HTTP=1).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import ipaddress
import logging
import os
import signal
import socket
from collections.abc import Coroutine, Mapping, Sequence
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx

from thump.config import Config, ServerConfig, StoreConfig
from thump.connector.link import CloudLink, Identity, Rejected, Revoked, enroll
from thump.connector.logins import Login, LoginError, load_logins
from thump.connector.logins import apply as apply_login
from thump.connector.upstream import UpstreamStore
from thump.connector.version import build_version
from thump.http_rules import LOGINS, POST, RULES, HttpRules, parse_rules
from thump.models import Check, CheckType
from thump.probes import SCHEMES, url_error
from thump.reasons import connection_reason
from thump.scheduler import Scheduler

log = logging.getLogger("thump.connector")

LAST_FLUSH = 5.0  # seconds; `docker stop` kills whatever still runs after 10


# Addresses that hand out a machine's own credentials or settings. They are never
# a service to monitor, so probing them takes an explicit --allow.
RESERVED = tuple(
    ipaddress.ip_network(n)
    for n in (
        "169.254.0.0/16",  # link-local: AWS, Google Cloud, Azure and others
        "fe80::/10",
        "fd00:ec2::/32",  # AWS over IPv6
        "100.100.100.200/32",  # Alibaba Cloud
        "168.63.129.16/32",  # Azure
    )
)


def is_reserved(address: str) -> bool:
    ip = ipaddress.ip_address(address.partition("%")[0])
    if isinstance(ip, ipaddress.IPv6Address):
        # Forms that carry an IPv4 address: ::ffff:a.b.c.d, NAT64 and the old ::a.b.c.d.
        ip = ip.ipv4_mapped or ip
        if isinstance(ip, ipaddress.IPv6Address) and any(
            ip in ipaddress.IPv6Network(n) for n in ("64:ff9b::/96", "::/96")
        ):
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return any(ip in net for net in RESERVED)


class Allowlist:
    """Hosts this connector may probe. Empty means everything but RESERVED."""

    def __init__(self, entries: Sequence[str]) -> None:
        self.hosts: set[str] = set()
        self.networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
        for raw in entries:
            entry = raw.strip().lower()
            if not entry:
                continue
            try:
                self.networks.append(ipaddress.ip_network(entry, strict=False))
            except ValueError:
                self.hosts.add(entry)

    def __bool__(self) -> bool:
        return bool(self.hosts or self.networks)

    def permits(self, url: str) -> bool:
        if not self:
            return True
        host = (urlsplit(url).hostname or "").lower()
        if host in self.hosts:
            return True
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            return False
        return any(ip in net for net in self.networks)


class ConnectorScheduler(Scheduler):
    """Decides on this host what may be probed. A refused check is reported as
    failed with the reason: staying silent would leave it "waiting" in Cloud,
    which answers 200."""

    def __init__(
        self,
        config: Config,
        store: UpstreamStore,
        client: httpx.AsyncClient,
        allow: Allowlist,
        *,
        allow_post: bool = False,
        logins: Mapping[str, Login] | None = None,
    ) -> None:
        super().__init__(config, store, client)
        self._allow = allow
        self._allow_post = allow_post
        self._logins = logins or {}

    async def observe(self, check: Check) -> tuple[bool, str]:
        url = check.url or ""
        scheme = url.partition("://")[0].lower()
        if "://" in url and scheme not in SCHEMES:
            return False, f"Not probed: this connector does not support {scheme[:20]}:// checks. Upgrade it"
        if (problem := url_error(url)) is not None:
            return False, f"Not probed: {problem}"
        if not self._allow.permits(url):
            return False, "Not probed: the host is not in this connector's --allow list"
        if not self._allow and (refused := await self._reserved(check)) is not None:
            return False, refused
        rules = check.http
        if rules.problem is not None:
            return False, f"Not probed: {rules.problem}"
        if rules.method == "POST" and not self._allow_post:
            return False, "Not probed: this connector does not send POST. Start it with --allow-post to let it"
        if rules.login is not None:
            try:
                check = replace(check, http=apply_login(self._logins, url, rules))
            except ValueError as e:
                return False, f"Not probed: {e}"
        return await super().observe(check)

    async def _reserved(self, check: Check) -> str | None:
        """Why this host is off limits without an --allow list. Looks the name up,
        because any name can point at a metadata address."""
        host = urlsplit(check.url or "").hostname
        limit = check.timeout.total_seconds() if check.timeout else 10.0
        try:
            async with asyncio.timeout(limit):
                found = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
        except TimeoutError:
            return f"Timed out: no DNS answer within {limit:g}s"
        except (OSError, ValueError) as e:
            return connection_reason(e) or f"Could not look up the host: {e}"
        if any(is_reserved(str(info[4][0])) for info in found):
            return "Not probed: link-local and cloud metadata addresses need an explicit --allow"
        return None


def _rules(raw: object) -> HttpRules:
    """What this version cannot follow must fail that check, and only that one."""
    try:
        return parse_rules(raw)
    except ValueError as e:
        return HttpRules(problem=f"{e}. This connector may be too old for this check")


def to_config(definitions: list[dict[str, Any]]) -> Config:
    """Turn Cloud's check definitions into the Config thump's Scheduler runs.

    The check *name* is Cloud's check id, so observations come back keyed by it.
    """
    checks = []
    for d in definitions:
        checks.append(
            Check(
                name=str(d["id"]),
                type=CheckType.PROBE,
                interval=timedelta(seconds=max(1, int(d["interval_seconds"]))),
                grace=timedelta(0),
                timeout=timedelta(seconds=max(1, int(d["timeout_seconds"]))),
                history=1,
                failure_threshold=int(d["failure_threshold"]),
                token="",
                url=str(d["url"]),
                expect_status=int(d["expect_status"]),
                http=_rules(d.get("http") or {}),
            )
        )
    return Config(
        store=StoreConfig(driver="upstream", dsn=""),
        server=ServerConfig(listen="", secret="", admin_token=None, timezone=ZoneInfo("UTC")),
        checks=tuple(checks),
    )


async def run(
    link: CloudLink,
    store: UpstreamStore,
    probe_client: httpx.AsyncClient,
    *,
    allow: Allowlist | None = None,
    allow_post: bool = False,
    logins: Mapping[str, Login] | None = None,
    config_interval: float = 30.0,
    flush_interval: float = 5.0,
) -> None:
    """Pull config, run the scheduler, and restart only the scheduler when the
    config changes. Returns when Cloud revokes the connector. When cancelled, it
    sends the results it still holds before it stops."""
    stopping = False
    scheduler_task: asyncio.Task[None] | None = None
    flusher = asyncio.create_task(store.run_flusher(interval=flush_interval))
    try:
        while not store.revoked:
            try:
                changed, definitions = await link.pull_config()
            except httpx.HTTPError as e:
                log.warning("config pull failed, keeping current checks: %s", e)
                changed = False
            if changed:
                if scheduler_task is not None:
                    scheduler_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await scheduler_task
                config = to_config(definitions)
                log.info("applying config with %d checks", len(config.checks))
                scheduler_task = asyncio.create_task(
                    ConnectorScheduler(
                        config, store, probe_client, allow or Allowlist([]), allow_post=allow_post, logins=logins
                    ).run()
                )
            await asyncio.sleep(config_interval)
    except Revoked:
        log.error("connector revoked; exiting")
    except asyncio.CancelledError:
        stopping = True
        raise
    finally:
        for task in (scheduler_task, flusher):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Revoked):
                    await task
        if stopping and store.pending and not store.revoked:
            with contextlib.suppress(TimeoutError, Revoked):
                async with asyncio.timeout(LAST_FLUSH):
                    await store.flush()
            if store.pending:
                log.warning("stopping with %d results not sent", store.pending)


async def _enroll_with_retry(cloud: httpx.AsyncClient, token: str, attempts: int = 30) -> Identity:
    # Cloud may still be starting; a refused token is final.
    for attempt in range(attempts):
        try:
            return await enroll(cloud, token, version=build_version())
        except httpx.HTTPError as e:
            log.info("Cloud not reachable yet (%s), retrying", e)
            await asyncio.sleep(min(2**attempt, 5))
    raise SystemExit("Cloud never became reachable")


def cloud_url_error(url: str, insecure: bool) -> str | None:
    """Results are signed but not encrypted by the connector itself, and the
    enrollment token is a secret, so both need TLS on any real network."""
    p = urlsplit(url)
    if p.scheme == "https" or (p.scheme == "http" and (insecure or p.hostname in ("localhost", "127.0.0.1", "::1"))):
        return None
    if p.scheme == "http":
        return "--cloud must be an https:// URL (--insecure-http allows http:// on a network you trust)"
    return "--cloud must be an https:// URL"


def probe_client() -> httpx.AsyncClient:
    # Same settings as the self-hosted server: never follow redirects, so a
    # 302 to a login page cannot report a dead service as up.
    return httpx.AsyncClient(
        follow_redirects=False,
        limits=httpx.Limits(max_connections=100, max_keepalive_connections=20),
        timeout=httpx.Timeout(10.0),
    )


async def amain(argv: Sequence[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="thump connector")
    p.add_argument("command", choices=["enroll", "run", "up"])
    p.add_argument("--cloud", default=os.environ.get("THUMP_CLOUD_URL"), help="Thump Cloud URL")
    p.add_argument("--identity", type=Path, default=Path(os.environ.get("THUMP_IDENTITY", "identity.json")))
    p.add_argument("--token", default=os.environ.get("THUMP_BOOTSTRAP_TOKEN"))
    p.add_argument("--allow", action="append", default=[], help="host, IP or CIDR this connector may probe")
    p.add_argument(
        "--allow-post",
        action="store_true",
        default=os.environ.get("THUMP_CONNECTOR_ALLOW_POST") == "1",
        help="let HTTP checks send POST",
    )
    p.add_argument("--logins", default=os.environ.get("THUMP_CONNECTOR_LOGINS"), help="file of logins for HTTP checks")
    p.add_argument("--insecure-http", action="store_true", default=os.environ.get("THUMP_INSECURE_HTTP") == "1")
    args = p.parse_args(argv)
    if not args.cloud:
        p.error("--cloud or THUMP_CLOUD_URL is required")
    if (problem := cloud_url_error(args.cloud, args.insecure_http)) is not None:
        p.error(problem)
    allow = Allowlist([*args.allow, *os.environ.get("THUMP_CONNECTOR_ALLOW", "").split(",")])
    try:
        logins = load_logins(Path(args.logins)) if args.logins and args.command != "enroll" else {}
    except LoginError as e:
        p.error(str(e))
    features = {RULES} | ({POST} if args.allow_post else set()) | ({LOGINS} if logins else set())

    async with httpx.AsyncClient(base_url=args.cloud, timeout=10) as cloud, probe_client() as probes:
        forgotten = False
        while True:
            if args.command == "enroll" or forgotten or not args.identity.exists():
                if args.command == "run":
                    p.error(f"no identity at {args.identity}; enroll first")
                if not args.token:
                    p.error("enrolling needs --token or THUMP_BOOTSTRAP_TOKEN")
                identity = await _enroll_with_retry(cloud, args.token)
                identity.save(args.identity)
                log.info("enrolled as %s; identity saved to %s", identity.connector_id, args.identity)
                if args.command == "enroll":
                    return
                forgotten = False
            link = CloudLink(cloud, Identity.load(args.identity), features=features)
            try:
                await run(link, UpstreamStore(link), probes, allow=allow, allow_post=args.allow_post, logins=logins)
                return  # revoked
            except Rejected as e:
                if args.command != "up" or not args.token:
                    raise
                # Only useful with a reusable demo token; real tokens are single use.
                # The old key stays in place until a new one is registered.
                log.warning("%s; enrolling again", e)
                forgotten = True


async def until_stopped(work: Coroutine[Any, Any, None]) -> None:
    """Run `work` until it ends or the process is told to stop. In a container the
    connector is process 1, for which the kernel ignores a SIGTERM without a handler."""
    task = asyncio.ensure_future(work)
    stopped = False

    def stop() -> None:
        nonlocal stopped
        stopped = True
        task.cancel()

    loop = asyncio.get_running_loop()
    with contextlib.suppress(NotImplementedError):  # Windows
        for s in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(s, stop)
    try:
        await task
    except asyncio.CancelledError:
        if not stopped:
            raise
        log.info("stopped")


def main() -> None:  # pragma: no cover - thin process entry point
    logging.basicConfig(
        level=os.environ.get("THUMP_LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s %(message)s"
    )
    asyncio.run(until_stopped(amain()))
