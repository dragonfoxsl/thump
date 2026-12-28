from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from thump.connector import cli, protocol
from thump.connector.link import CloudLink, Identity, NotNow, Rejected, Revoked, enroll
from thump.connector.upstream import UpstreamStore
from thump.models import Event
from thump.scheduler import Scheduler

from .fake_cloud import FakeCloud

T0 = datetime(2026, 12, 12, 9, 0, tzinfo=timezone.utc)
CHECK = {
    "id": "chk_1",
    "url": "http://10.0.0.5/health",
    "interval_seconds": 10,
    "timeout_seconds": 5,
    "expect_status": 200,
    "failure_threshold": 2,
}


CLOUD = ("--insecure-http", "--cloud", "http://cloud.test")


def target(statuses: list[int]) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(statuses.pop(0))))


async def connected(cloud: FakeCloud) -> tuple[CloudLink, Identity]:
    client = cloud.client()
    identity = await enroll(client, "boot")
    return CloudLink(client, identity, clock=lambda: cloud.now), identity


# Protocol --------------------------------------------------------------------


def test_signature_covers_every_field() -> None:
    key = Ed25519PrivateKey.generate()
    pub = protocol.load_public_key(protocol.public_key_text(key))
    base = dict(method="POST", path="/p", connector_id="c", seq=1, timestamp=2, body=b"x")
    sig = protocol.sign(key, **base).signature  # type: ignore[arg-type]
    assert protocol.verify(pub, signature=sig, **base)  # type: ignore[arg-type]
    for field, value in [
        ("method", "GET"),
        ("path", "/q"),
        ("connector_id", "d"),
        ("seq", 9),
        ("timestamp", 3),
        ("body", b"y"),
    ]:
        assert not protocol.verify(pub, signature=sig, **{**base, field: value})  # type: ignore[arg-type]
    assert not protocol.verify(pub, signature="not-base64!", **base)  # type: ignore[arg-type]


def test_public_keys_must_be_32_bytes() -> None:
    with pytest.raises(ValueError):
        protocol.load_public_key(protocol.b64url(b"short"))


# Link ------------------------------------------------------------------------


async def test_enroll_refused_token() -> None:
    with pytest.raises(Rejected):
        await enroll(FakeCloud().client(), "wrong")


async def test_config_pull_uses_etag() -> None:
    cloud = FakeCloud(checks=[CHECK])
    link, _ = await connected(cloud)
    assert await link.pull_config() == (True, [CHECK])
    assert await link.pull_config() == (False, [CHECK])


async def test_send_treats_a_409_for_our_own_seq_as_delivered() -> None:
    cloud = FakeCloud()
    link, _ = await connected(cloud)
    seq = link.next_seq()
    cloud.lose_next_response = True
    with pytest.raises(httpx.ReadTimeout):
        await link.send([{"check_id": "chk_1", "ok": True, "at": T0.isoformat()}], seq)
    assert await link.send([{"check_id": "chk_1", "ok": True, "at": T0.isoformat()}], seq) == {
        "seq": seq,
        "duplicate": True,
    }
    assert len(cloud.received) == 1


async def test_send_jumps_past_a_sequence_that_fell_behind() -> None:
    cloud = FakeCloud()
    link, identity = await connected(cloud)
    cloud.last_seq[identity.connector_id] = 10**18
    result = await link.send([], link.next_seq())
    assert result["seq"] == 10**18 + 1


async def test_send_rejects_malformed_and_unauthorized() -> None:
    cloud = FakeCloud()
    link, _ = await connected(cloud)
    cloud.fail_next_with = 400
    with pytest.raises(Rejected):
        await link.send([], link.next_seq())
    skewed = CloudLink(link._client, link._id, clock=lambda: cloud.now - 1000)
    with pytest.raises(NotNow, match="clock"):
        await skewed.send([], skewed.next_seq())


async def test_identity_file_is_owner_only(tmp_path: Path) -> None:
    _, identity = await connected(FakeCloud())
    path = tmp_path / "identity.json"
    identity.save(path)
    assert path.stat().st_mode & 0o777 == 0o600
    assert Identity.load(path).connector_id == identity.connector_id
    path.write_text(json.dumps({"connector_id": "x", "private_key": "nope"}))
    with pytest.raises(ValueError):
        Identity.load(path)


# UpstreamStore with thump's real Scheduler -----------------------------------


async def test_scheduler_results_reach_cloud_in_order_after_an_outage() -> None:
    cloud = FakeCloud(checks=[CHECK])
    link, _ = await connected(cloud)
    store = UpstreamStore(link)
    config = cli.to_config([CHECK])
    sched = Scheduler(config, store, target([500, 500, 200]), clock=lambda: T0)

    cloud.down = True
    for _ in range(3):
        await sched.probe_once(config.checks[0])
        assert not await store.flush()
    assert store.pending == 3 and (await store.get_state("chk_1")).last_result_ok is True

    cloud.down = False
    assert await store.flush()
    assert [o["ok"] for o in cloud.received] == [False, False, True]
    assert store.pending == 0 and store.stats.sent == 3


async def test_buffer_is_bounded_and_never_drops_the_batch_in_flight() -> None:
    cloud = FakeCloud()
    link, _ = await connected(cloud)
    store = UpstreamStore(link, max_buffer=3, batch_size=2)
    ev = Event(at=T0, kind="probe_fail")
    await store.record_failure("chk_1", T0, ev, 1)
    await store.record_failure("chk_1", T0, ev, 1)
    cloud.down = True
    assert not await store.flush()  # freezes the first two as in flight
    for _ in range(4):
        await store.record_failure("chk_1", T0, ev, 1)
    assert store.pending == 3 and store.stats.dropped_overflow == 3
    cloud.down = False
    assert await store.flush()
    assert len(cloud.received) == 3


async def test_rejected_batches_are_dropped_and_revocation_stops_uploads() -> None:
    cloud = FakeCloud()
    link, identity = await connected(cloud)
    store = UpstreamStore(link)
    await store.record_success("chk_1", T0, Event(at=T0, kind="probe_ok"), 1)
    cloud.fail_next_with = 400
    assert await store.flush() and store.pending == 0

    await store.record_success("chk_1", T0, Event(at=T0, kind="probe_ok"), 1)
    cloud.revoked.add(identity.connector_id)
    with pytest.raises(Revoked):
        await store.flush()
    assert store.revoked and not await store.healthy()
    await store.run_flusher(interval=0.01)  # returns immediately once revoked


async def test_store_protocol_reads() -> None:
    link, _ = await connected(FakeCloud())
    store = UpstreamStore(link)
    await store.connect()
    assert await store.acquire_probe_lease("me", 1.0)
    assert await store.get_events("chk_1", 5) == []
    assert (await store.get_states(["a"]))["a"].last_result_ok is None
    await store.close()


async def test_flusher_backs_off_while_cloud_is_down_then_recovers() -> None:
    cloud = FakeCloud()
    link, _ = await connected(cloud)
    store = UpstreamStore(link)
    cloud.down = True
    await store.record_success("chk_1", T0, Event(at=T0, kind="probe_ok"), 1)
    task = asyncio.create_task(store.run_flusher(interval=0.01, max_backoff=0.02))
    await asyncio.sleep(0.05)
    assert store.stats.failed_flushes >= 1 and store.pending == 1
    cloud.down = False
    await asyncio.sleep(0.1)
    task.cancel()
    assert store.pending == 0


# Allowlist and config --------------------------------------------------------


def test_allowlist() -> None:
    allow = cli.Allowlist(["10.0.0.0/8", "payments.internal", " "])
    assert allow.permits("http://10.1.2.3:8080/x")
    assert allow.permits("https://PAYMENTS.internal/health")
    assert not allow.permits("http://169.254.169.254/latest/meta-data")
    assert not allow.permits("http://other.internal/")
    assert allow.permits("postgres://10.1.2.3") and allow.permits("dns://payments.internal")
    assert not allow.permits("tcp://192.168.0.1:22")
    assert cli.Allowlist([]).permits("http://anything/")


async def test_checks_it_must_not_or_cannot_run_are_reported_as_failed(caplog: pytest.LogCaptureFixture) -> None:
    link, _ = await connected(FakeCloud())
    store = UpstreamStore(link)
    urls = {
        "http://10.0.0.5/health": "HTTP 200",
        "http://169.254.169.254/": "Not probed: the host is not in this connector's --allow list",
        "tcp://169.254.169.254:80": "Not probed: the host is not in this connector's --allow list",
        "dns://other.internal": "Not probed: the host is not in this connector's --allow list",
        "gopher://10.0.0.5": "Not probed: this connector does not support gopher:// checks. Upgrade it",
        "tcp://10.0.0.5": "Not probed: tcp urls need a port, like tcp://10.0.0.5:5432",
        "http://[bad": "Not probed: url is not valid: Invalid IPv6 URL",
    }
    config = cli.to_config([{**CHECK, "id": url, "url": url} for url in urls])
    sched = cli.ConnectorScheduler(config, store, target([200]), cli.Allowlist(["10.0.0.0/8"]))
    with caplog.at_level(logging.WARNING):
        for check in config.checks:
            await sched.probe_once(check)
    assert {o["check_id"]: o["detail"] for o in store._buffer} == urls
    assert [o["ok"] for o in store._buffer] == [True] + [False] * 6
    assert "--allow list" in caplog.text


async def test_other_schemes_are_probed_and_announced() -> None:
    cloud = FakeCloud()
    link, _ = await connected(cloud)
    await link.pull_config()
    assert {"http", "https", "tcp", "dns", "tls", "postgres", "redis"} <= set(cloud.probes.split(","))

    async with await asyncio.start_server(lambda _r, w: w.close(), "127.0.0.1", 0) as server:
        url = f"tcp://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        config = cli.to_config([{**CHECK, "url": url}])
        sched = cli.ConnectorScheduler(config, UpstreamStore(link), target([]), cli.Allowlist(["127.0.0.1"]))
        assert await sched.probe_once(config.checks[0])


# The run loop and CLI ---------------------------------------------------------


async def test_run_applies_config_changes_and_exits_on_revocation() -> None:
    cloud = FakeCloud(checks=[CHECK])
    link, identity = await connected(cloud)
    store = UpstreamStore(link)
    task = asyncio.create_task(cli.run(link, store, target([200] * 100), config_interval=0.01, flush_interval=0.01))
    await asyncio.sleep(0.05)
    cloud.checks = [{**CHECK, "id": "chk_9"}]
    await asyncio.sleep(0.05)
    cloud.down = True  # a failed pull keeps the current checks
    await asyncio.sleep(0.03)
    cloud.down = False
    cloud.revoked.add(identity.connector_id)
    await asyncio.wait_for(task, timeout=2)
    assert {o["check_id"] for o in cloud.received} <= {"chk_1", "chk_9"}


async def test_cli_up_enrolls_then_runs_and_re_enrolls_when_forgotten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cloud = FakeCloud(tokens={"demo"})
    real = httpx.AsyncClient

    def fake_client(*args: object, **kwargs: object) -> httpx.AsyncClient:
        kwargs.pop("base_url", None)
        return real(transport=cloud.transport(), base_url="http://cloud.test")

    monkeypatch.setattr(cli.httpx, "AsyncClient", fake_client)
    monkeypatch.setattr(
        cli, "probe_client", lambda: real(transport=httpx.MockTransport(lambda _r: httpx.Response(200)))
    )
    runs: list[str] = []

    async def fake_run(link: CloudLink, store: UpstreamStore, probes: httpx.AsyncClient, **_: object) -> None:
        runs.append(link._id.connector_id)
        if len(runs) == 1:
            cloud.tokens.add("demo")  # an in-memory Cloud restarted with the demo token
            raise Rejected("unauthorized")

    monkeypatch.setattr(cli, "run", fake_run)
    identity = tmp_path / "id.json"
    await cli.amain(["up", *CLOUD, "--identity", str(identity), "--token", "demo"])
    assert len(runs) == 2 and identity.exists()

    # A used token cannot replace the key, so the old key must survive the attempt.
    before, cloud.tokens = identity.read_text(), set()
    runs.clear()
    with pytest.raises(Rejected):
        await cli.amain(["up", *CLOUD, "--identity", str(identity), "--token", "used"])
    assert identity.read_text() == before

    with pytest.raises(SystemExit):
        await cli.amain(["run", *CLOUD, "--identity", str(tmp_path / "missing.json")])
    with pytest.raises(SystemExit):
        await cli.amain(["enroll", *CLOUD, "--identity", str(tmp_path / "x.json")])

    cloud.tokens.add("t2")
    await cli.amain(["enroll", *CLOUD, "--identity", str(tmp_path / "e.json"), "--token", "t2"])
    assert (tmp_path / "e.json").exists()


async def test_enroll_retries_until_cloud_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    cloud = FakeCloud()
    cloud.down = True
    sleeps: list[float] = []

    async def fake_sleep(s: float) -> None:
        sleeps.append(s)
        cloud.down = len(sleeps) < 2

    monkeypatch.setattr(cli.asyncio, "sleep", fake_sleep)
    identity = await cli._enroll_with_retry(cloud.client(), "boot")
    assert identity.connector_id.startswith("con_") and len(sleeps) == 2
    cloud.down = True
    with pytest.raises(SystemExit):
        await cli._enroll_with_retry(cloud.client(), "boot", attempts=1)


async def test_a_wrong_clock_is_waited_out_and_loses_nothing() -> None:
    cloud = FakeCloud(checks=[CHECK])
    enrolled, identity = await connected(cloud)
    off_by = 3600
    link = CloudLink(enrolled._client, identity, clock=lambda: cloud.now + off_by)
    store = UpstreamStore(link)
    await store.record_success("chk_1", T0, Event(at=T0, kind="probe_ok"), 1)
    with pytest.raises(NotNow, match="clock"):
        await link.pull_config()
    assert not await store.flush() and store.pending == 1
    off_by = 0
    assert (await link.pull_config())[0]
    assert await store.flush() and len(cloud.received) == 1


@pytest.mark.parametrize("body", ["<html>Sign in to the proxy</html>", "[]", '{"detail": "something else"}'])
async def test_a_foreign_401_does_not_condemn_the_key(body: str) -> None:
    _, identity = await connected(FakeCloud())
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _r: httpx.Response(401, text=body)), base_url="http://cloud.test"
    )
    with pytest.raises(NotNow):
        await CloudLink(client, identity).pull_config()


@pytest.mark.parametrize(
    ("address", "reserved"),
    [
        ("169.254.169.254", True),
        ("fe80::1%eth0", True),
        ("fd00:ec2::254", True),
        ("::ffff:169.254.169.254", True),
        ("64:ff9b::a9fe:a9fe", True),
        ("::a9fe:a9fe", True),
        ("10.0.0.5", False),
        ("127.0.0.1", False),
        ("::1", False),
        ("fd12::5", False),
    ],
)
def test_reserved_addresses(address: str, reserved: bool) -> None:
    assert cli.is_reserved(address) is reserved


async def test_metadata_addresses_need_an_explicit_allow() -> None:
    link, _ = await connected(FakeCloud())

    async def result(url: str, *allow: str) -> tuple[bool, str]:
        config = cli.to_config([{**CHECK, "url": url}])
        sched = cli.ConnectorScheduler(config, UpstreamStore(link), target([200]), cli.Allowlist(allow))
        return await sched.observe(config.checks[0])

    refused = (False, "Not probed: link-local and cloud metadata addresses need an explicit --allow")
    assert await result("http://169.254.169.254/latest/meta-data") == refused
    assert await result("http://2852039166/") == refused  # the same address as one number
    assert await result("tcp://[fe80::1]:80") == refused
    assert (await result("http://169.254.169.254/", "169.254.169.254"))[0]
    assert (await result("http://127.0.0.1/"))[0]
    assert "DNS lookup failed" in (await result("http://nowhere.invalid/"))[1]


@pytest.mark.parametrize(
    ("url", "insecure", "fine"),
    [
        ("https://cloud.test", False, True),
        ("http://localhost:8080", False, True),
        ("http://cloud.test", False, False),
        ("http://cloud.test", True, True),
        ("cloud.test", True, False),
    ],
)
def test_cloud_must_be_https(url: str, insecure: bool, fine: bool) -> None:
    assert (cli.cloud_url_error(url, insecure) is None) is fine
