"""Outbound prober. Reaches endpoints on the private network because IT LIVES
THERE — this is the half of the system the external uptime vendor cannot do.

The scheduler only WRITES state. It never decides up/down; that is the
evaluator's job, computed at read time.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone

import httpx

from thump.config import Config
from thump.models import Check, CheckType, Event
from thump.probes import HTTP_SCHEMES, probe
from thump.reasons import failure_reason
from thump.store.base import Store, StoreUnavailable

log = logging.getLogger("thump.scheduler")

Clock = Callable[[], datetime]
Sleep = Callable[[float], Awaitable[None]]
Monotonic = Callable[[], float]
Jitter = Callable[[], float]


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _target(url: str) -> str:
    """host:port only: the rest of a URL can hold credentials."""
    return url.partition("://")[2].partition("/")[0].partition("?")[0].rpartition("@")[2]


class Scheduler:
    # Ceiling on the random startup delay. A long-interval check should not
    # wait its whole interval before the first probe; a few seconds is plenty
    # to decorrelate replicas and stagger checks that boot on the same instant.
    JITTER_CAP = 5.0

    def __init__(
        self,
        config: Config,
        store: Store,
        client: httpx.AsyncClient,
        clock: Clock = _utcnow,
        *,
        holder: str | None = None,
        lease_ttl: float = 60.0,
        sleep: Sleep = asyncio.sleep,
        monotonic: Monotonic = time.monotonic,
        jitter: Jitter = random.random,
    ) -> None:
        self._config = config
        self._store = store
        self._client = client
        self._clock = clock
        # Identity for the probe lease: this replica, unique per process.
        self._holder = holder or uuid.uuid4().hex
        self._lease_ttl = lease_ttl
        self._sleep = sleep
        self._monotonic = monotonic
        self._jitter = jitter
        self._is_leader = False
        self._lease_deadline = 0.0
        self._lease_ready = asyncio.Event()
        # Why each failing probe last failed, so the log gets one line per
        # change instead of one per probe.
        self._failing: dict[str, str] = {}

    async def observe(self, check: Check) -> tuple[bool, str]:
        """Probe once. Returns the result and, in words, what was found."""
        assert check.url is not None  # guaranteed by config validation
        timeout = check.timeout.total_seconds()
        if check.url.partition("://")[0].lower() not in HTTP_SCHEMES:
            return await probe(check.url, timeout)
        rules = check.http
        # httpx counts its timeout anew for each step and each piece of the answer,
        # so a slow drip would never end. Who waits for all of it needs a deadline.
        limit = rules.max_seconds or (timeout if rules.reads_answer else None)
        try:
            async with asyncio.timeout(limit):
                async with self._client.stream(url=check.url, timeout=timeout, **rules.request()) as response:
                    return await rules.judge(response, check.expect_status)
        except TimeoutError:
            return False, f"Too slow: no full answer within {limit:g}s"
        except (httpx.HTTPError, httpx.InvalidURL) as e:
            return False, failure_reason(e, timeout)

    async def probe_once(self, check: Check) -> bool:
        ok, detail = await self.observe(check)
        self._log_change(check, ok, detail)

        # Timestamp completion, not request start. Slow observations should not
        # look older than work that completed while they were in flight.
        now = self._clock()
        event = Event(
            at=now, kind="probe_ok" if ok else "probe_fail", detail=detail
        )
        if ok:
            await self._store.record_success(check.name, now, event, check.history)
        else:
            await self._store.record_failure(check.name, now, event, check.history)
        return ok

    def _log_change(self, check: Check, ok: bool, detail: str) -> None:
        assert check.url is not None
        before = self._failing.get(check.name)
        if ok and before is not None:
            del self._failing[check.name]
            log.info("probe %s (%s) recovered: %s", check.name, _target(check.url), detail)
        elif not ok and before != detail:
            self._failing[check.name] = detail
            log.warning("probe %s (%s) failed: %s", check.name, _target(check.url), detail)

    async def _loop(self, check: Check) -> None:
        assert check.interval is not None  # guaranteed by run()'s guard
        interval = check.interval.total_seconds()
        # Stagger the first probe so multiple replicas — and many checks that
        # boot on the same instant — do not all strike the same endpoint at once.
        await self._sleep(self._jitter() * min(interval, self.JITTER_CAP))
        while True:
            start = self._monotonic()
            try:
                # A dedicated task renews the process-wide lease independently
                # of check cadence and slow HTTP requests.
                if self._is_leader and start < self._lease_deadline:
                    await self.probe_once(check)
                elif self._is_leader:
                    # Never trust a locally cached leadership result beyond the
                    # Redis TTL, even if the renewal request itself is stalled.
                    self._is_leader = False
            except StoreUnavailable as e:
                # Do not kill the loop: /healthz already reports the store, and
                # k8s will restart us. Keep trying.
                log.error("probe %s: store unavailable: %s", check.name, e)
            except Exception:
                # Never let one check's unexpected failure tear down the whole
                # TaskGroup (and thus every other probe loop) via run(). Log and
                # keep retrying on the next tick instead of failing open.
                log.exception("probe %s: unexpected error", check.name)
            # Fixed-RATE, not fixed-delay: the next tick is scheduled relative
            # to this one's start, so a slow probe does not drag the cadence out.
            elapsed = self._monotonic() - start
            await self._sleep(max(0.0, interval - elapsed))

    async def _lease_loop(self) -> None:
        renewal_interval = self._lease_ttl / 3
        while True:
            attempt_started = self._monotonic()
            try:
                self._is_leader = await self._store.acquire_probe_lease(
                    self._holder, self._lease_ttl
                )
                self._lease_deadline = (
                    attempt_started + self._lease_ttl if self._is_leader else 0.0
                )
            except StoreUnavailable as e:
                self._is_leader = False
                self._lease_deadline = 0.0
                log.error("probe lease: store unavailable: %s", e)
            except Exception:
                self._is_leader = False
                self._lease_deadline = 0.0
                log.exception("probe lease: unexpected error")
            finally:
                # Let run() start probe loops only after the initial election
                # attempt has produced a definite leader/follower state.
                self._lease_ready.set()
            await self._sleep(renewal_interval)

    async def run(self) -> None:
        probes = [
            c
            for c in self._config.checks
            if c.type is CheckType.PROBE and c.enabled
        ]
        for check in probes:
            if check.interval is None:
                # Check.interval is optional since cron schedules landed, but
                # _loop sleeps on it. Config already forbids a probe without an
                # interval, so this is unreachable via YAML — fail at startup
                # rather than AttributeError on the first tick if that changes.
                raise ValueError(f"probe {check.name!r} has no interval")

        if not probes:
            await asyncio.Event().wait()  # nothing to do; block until cancelled
        async with asyncio.TaskGroup() as tg:
            tg.create_task(self._lease_loop())
            await self._lease_ready.wait()
            for check in probes:
                tg.create_task(self._loop(check))
