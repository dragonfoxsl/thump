"""Told to stop, a connector sends what it still holds and leaves at once."""

from __future__ import annotations

import asyncio
import os
import signal
from collections.abc import Callable

import httpx
import pytest

from thump.connector import cli
from thump.connector.link import CloudLink, enroll
from thump.connector.upstream import UpstreamStore
from thump.scheduler import Scheduler

from .fake_cloud import FakeCloud

CHECK = {
    "id": "chk_1",
    "url": "http://10.0.0.5/health",
    "interval_seconds": 60,
    "timeout_seconds": 5,
    "expect_status": 200,
    "failure_threshold": 2,
}


@pytest.fixture(autouse=True)
def _probe_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    # The first probe otherwise waits up to 5 seconds, as long as `until` does.
    monkeypatch.setattr(Scheduler, "JITTER_CAP", 0.0)


async def until(true: Callable[[], object]) -> None:
    async with asyncio.timeout(5):
        while not true():
            await asyncio.sleep(0.01)


async def start(cloud: FakeCloud) -> tuple[UpstreamStore, asyncio.Task[None]]:
    client = cloud.client()
    link = CloudLink(client, await enroll(client, "boot"), clock=lambda: cloud.now)
    store = UpstreamStore(link)
    await link.pull_config()  # so that `down` below cannot get in the way of the checks
    link._etag = None
    probes = httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(200)))
    work = cli.run(link, store, probes, allow=cli.Allowlist(["10.0.0.0/8"]))
    return store, asyncio.create_task(cli.until_stopped(work))


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
async def test_a_stop_signal_sends_what_is_left(sig: signal.Signals, monkeypatch: pytest.MonkeyPatch) -> None:
    cloud = FakeCloud(checks=[CHECK])

    async def never(_self: UpstreamStore, **_: object) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(UpstreamStore, "run_flusher", never)
    store, connector = await start(cloud)
    await until(lambda: store.pending)
    assert cloud.received == []
    os.kill(os.getpid(), sig)
    async with asyncio.timeout(2):
        await connector
    assert [o["check_id"] for o in cloud.received] == ["chk_1"] and store.pending == 0


async def test_an_unreachable_cloud_does_not_keep_it_from_stopping(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(cli, "LAST_FLUSH", 0.1)
    store, connector = await start(FakeCloud(checks=[CHECK]))

    async def hangs(*_: object) -> dict[str, object]:
        await asyncio.Event().wait()
        return {}

    monkeypatch.setattr(store._link, "send", hangs)
    await until(lambda: store.pending)
    os.kill(os.getpid(), signal.SIGTERM)
    async with asyncio.timeout(2):
        await connector
    assert "stopping with 1 results not sent" in caplog.text


async def test_only_a_signal_counts_as_being_stopped() -> None:
    async def cancelled() -> None:
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await cli.until_stopped(cancelled())
