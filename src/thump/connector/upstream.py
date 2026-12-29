"""UpstreamStore: thump's Store protocol, backed by Cloud instead of a database.

This is the seam the build plan bets on. thump's `Scheduler` already does
everything a connector needs (probe on an interval, time-stamp completion,
write success or failure). Giving it this store instead of SQLite or Redis
turns it into a connector without touching the scheduler.

Writes go into a bounded, ordered buffer. A flusher sends the buffer to Cloud
in batches, oldest first, and keeps it through outages. When the buffer is
full the oldest observation is dropped and counted: the newest results are
the ones that decide whether a check is up now.
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import httpx

from thump.connector.link import CloudLink, Rejected, Revoked
from thump.models import CheckState, Event

log = logging.getLogger("thump.connector")


@dataclass(slots=True)
class Stats:
    sent: int = 0
    dropped_overflow: int = 0
    dropped_by_cloud: int = 0
    failed_flushes: int = 0


class UpstreamStore:
    def __init__(self, link: CloudLink, *, max_buffer: int = 10_000, batch_size: int = 500) -> None:
        self._link = link
        self._buffer: deque[dict[str, Any]] = deque()
        self._max_buffer = max_buffer
        self._batch_size = batch_size
        # Local mirror so the Store protocol's reads have an answer. Cloud is
        # the source of truth; the connector never decides up or down.
        self._states: dict[str, CheckState] = {}
        self._wake = asyncio.Event()
        # The batch being delivered and the sequence it was signed with. Both
        # stay fixed until Cloud confirms, so a retry can never double-apply.
        self._inflight: tuple[int, list[dict[str, Any]]] | None = None
        self.stats = Stats()
        self.revoked = False

    # thump.store.base.Store ------------------------------------------------

    async def connect(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def healthy(self) -> bool:
        return not self.revoked

    async def get_state(self, name: str) -> CheckState:
        return self._states.get(name, CheckState())

    async def get_states(self, names: Sequence[str]) -> dict[str, CheckState]:
        return {n: await self.get_state(n) for n in names}

    async def record_success(self, name: str, at: datetime, event: Event, history: int) -> None:
        self._states[name] = CheckState(last_seen=at, last_result_ok=True, consecutive_failures=0)
        self._enqueue(name, at, event, ok=True)

    async def record_failure(self, name: str, at: datetime, event: Event, history: int) -> None:
        prev = self._states.get(name, CheckState())
        self._states[name] = CheckState(
            last_seen=prev.last_seen, last_result_ok=False, consecutive_failures=prev.consecutive_failures + 1
        )
        self._enqueue(name, at, event, ok=False)

    async def get_events(self, name: str, limit: int) -> list[Event]:
        return []

    async def acquire_probe_lease(self, holder: str, ttl: float) -> bool:
        # One connector process per network for now; HA connectors would need
        # a lease from Cloud, which is out of scope for the prototype.
        return True

    # Upstream --------------------------------------------------------------

    @property
    def pending(self) -> int:
        return len(self._buffer)

    def _enqueue(self, check_id: str, at: datetime, event: Event, *, ok: bool) -> None:
        # Never drop what is in flight: it may already be applied in Cloud.
        inflight = len(self._inflight[1]) if self._inflight else 0
        if len(self._buffer) >= self._max_buffer and len(self._buffer) > inflight:
            del self._buffer[inflight]
            self.stats.dropped_overflow += 1
        self._buffer.append({"check_id": check_id, "ok": ok, "at": at.isoformat(), "detail": event.detail})
        self._wake.set()

    async def flush(self) -> bool:
        """Send everything buffered, in order. False if Cloud was unreachable;
        the unsent observations stay buffered for the next attempt."""
        while self._buffer:
            if self._inflight is None:
                batch = [self._buffer[i] for i in range(min(self._batch_size, len(self._buffer)))]
                self._inflight = (self._link.next_seq(), batch)
            seq, batch = self._inflight
            try:
                result = await self._link.send(batch, seq)
            except Revoked:
                self.revoked = True
                log.error("connector revoked by Cloud; stopping uploads")
                raise
            except Rejected as e:
                # Retrying cannot fix it; drop this batch rather than wedge the queue.
                log.error("Cloud rejected a batch of %d: %s", len(batch), e)
                self._done(batch)
                continue
            except httpx.HTTPError as e:
                self.stats.failed_flushes += 1
                log.warning("Cloud did not take the results, keeping %d observations: %s", len(self._buffer), e)
                return False
            self._done(batch)
            self.stats.sent += len(batch)
            self.stats.dropped_by_cloud += int(result.get("dropped", 0))
        return True

    def _done(self, batch: list[dict[str, Any]]) -> None:
        self._inflight = None
        for _ in batch:
            self._buffer.popleft()

    async def run_flusher(self, *, interval: float = 5.0, max_backoff: float = 60.0) -> None:
        backoff = 0.0
        while not self.revoked:
            if backoff:
                # Cloud was unreachable: wait out the backoff, new observations
                # just join the buffer meanwhile.
                await asyncio.sleep(backoff)
            else:
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=interval)
                except TimeoutError:
                    pass
            self._wake.clear()
            ok = await self.flush()
            backoff = 0.0 if ok else min(max(backoff * 2, interval), max_backoff)
