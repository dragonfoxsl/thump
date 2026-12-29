"""HTTP rules on a connector: what the host decides, whatever Cloud asks for."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest

from thump.connector import cli
from thump.connector.logins import LoginError, covers, load_logins
from thump.connector.upstream import UpstreamStore

from .fake_cloud import FakeCloud
from .test_connector import CHECK, connected

LOGINS = """
billing:
  urls: ["https://billing.internal/health", "https://billing.internal/live/"]
  headers:
    Authorization: Bearer ${BILLING_TOKEN}
poster:
  urls: ["https://billing.internal/"]
  methods: [POST]
  headers: {X-Api-Key: abc}
"""
ENV = {"BILLING_TOKEN": "s3cret: # 'x"}
BILLING = "https://billing.internal/health"


async def observe(
    tmp_path: Path, http: Any, url: str = BILLING, *, post: bool = False
) -> tuple[tuple[bool, str], list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def answer(r: httpx.Request) -> httpx.Response:
        seen.append(r)
        return httpx.Response(200)

    file = tmp_path / "logins.yaml"
    file.write_text(LOGINS)
    link, _ = await connected(FakeCloud())
    config = cli.to_config([CHECK | {"url": url, "http": http}])
    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
        sched = cli.ConnectorScheduler(
            config,
            UpstreamStore(link),
            client,
            cli.Allowlist(["billing.internal", "evil.example"]),
            allow_post=post,
            logins=load_logins(file, ENV),
        )
        return await sched.observe(config.checks[0]), seen


async def test_rules_from_cloud_are_followed(tmp_path: Path) -> None:
    assert (await observe(tmp_path, {"expect_status": "204"}))[0] == (False, "HTTP 200, expected 204")
    assert (await observe(tmp_path, None))[0] == (True, "HTTP 200")


async def test_a_rule_it_does_not_know_fails_only_that_check(tmp_path: Path) -> None:
    (ok, detail), seen = await observe(tmp_path, {"expect_moon": "full"})
    assert not ok and not seen
    assert detail == "Not probed: unknown HTTP rule 'expect_moon'. This connector may be too old for this check"


async def test_post_takes_a_decision_on_this_host(tmp_path: Path) -> None:
    (ok, detail), seen = await observe(tmp_path, {"method": "POST"})
    assert not ok and not seen and "--allow-post" in detail
    assert (await observe(tmp_path, {"method": "POST"}, post=True))[0] == (True, "HTTP 200")


async def test_a_login_is_sent_and_wins_over_a_header_of_the_check(tmp_path: Path) -> None:
    http = {"login": "billing", "headers": {"authorization": "other", "X-A": "b"}}
    found, (request,) = await observe(tmp_path, http)
    assert found == (True, "HTTP 200")
    assert request.headers.get_list("authorization") == ["Bearer s3cret: # 'x"]
    assert request.headers["x-a"] == "b"


@pytest.mark.parametrize(
    ("http", "url", "says"),
    [
        ({"login": "billing"}, "https://evil.example/health", "is not for this URL"),
        ({"login": "billing"}, "http://billing.internal/health", "is not for this URL"),
        ({"login": "billing"}, "https://billing.internal/admin", "is not for this URL"),
        ({"login": "nope"}, BILLING, "no login called nope"),
        ({"login": "billing", "method": "POST"}, BILLING, "is not for POST"),
        ({"login": "poster"}, BILLING, "is not for GET"),
    ],
)
async def test_a_login_goes_nowhere_else(tmp_path: Path, http: Any, url: str, says: str) -> None:
    (ok, detail), seen = await observe(tmp_path, http, url, post=True)
    assert not ok and not seen
    assert says in detail and "s3cret" not in detail


@pytest.mark.parametrize(
    ("entry", "url", "fine"),
    [
        ("https://b.internal/health", "https://B.internal:443/health", True),
        ("https://b.internal/health", "https://b.internal/health?all=1", False),
        ("https://b.internal/health", "https://b.internal/health/x", False),
        ("https://b.internal", "https://b.internal/any?x=1", True),
        ("https://b.internal/live/", "https://b.internal/live/db?x=1", True),
        ("https://b.internal/live/", "https://b.internal/live", False),
        ("https://b.internal/live/", "https://b.internal/live/../admin", False),
        ("https://b.internal/live/", "https://b.internal/live/%2e%2e/admin", False),
        ("https://b.internal/live/", "https://b.internal/live/..;/admin", False),
        ("https://b.internal/live/", "https://b.internal/live\\..\\admin", False),
        ("https://b.internal/", "https://b.internal:8443/", False),
        ("https://b.internal/", "https://b.internal.evil.example/", False),
        ("https://b.internal/", "https://b.internal@evil.example/", False),
        ("https://b.internal/", "https://b.internal\\@evil.example/", False),
        ("https://b.internal/", "https://user@b.internal/", False),
        ("https://b.internal/", "https://b.internal:x/", False),
    ],
)
def test_what_a_login_covers(entry: str, url: str, fine: bool) -> None:
    assert covers(entry, url) is fine


@pytest.mark.parametrize(
    ("text", "says"),
    [
        ("", "must map login names"),
        ("a: [s3cret\n", "line 2"),
        ("a: 1", "needs urls and headers"),
        ("a: {urls: [], headers: {b: c}}", "urls must be a list"),
        ("a: {urls: ['tcp://b:1'], headers: {b: c}}", "only http and https"),
        ("a: {urls: ['http://u:p@b'], headers: {b: c}}", "without a user name"),
        ("a: {urls: ['http://b'], headers: {}}", "headers must map"),
        ("a: {urls: ['http://b'], headers: {b: '${NOPE}'}}", "NOPE is not set"),
        ("a: {urls: ['http://b'], headers: {b: c}, methods: [DELETE]}", "methods must be"),
        ("'a b': {urls: ['http://b'], headers: {b: c}}", "login must be a name"),
    ],
)
def test_a_logins_file_that_cannot_be_used(tmp_path: Path, text: str, says: str) -> None:
    file = tmp_path / "logins.yaml"
    file.write_text(text)
    with pytest.raises(LoginError) as e:
        load_logins(file, {})
    assert says in str(e.value) and "s3cret" not in str(e.value)
    with pytest.raises(LoginError, match="cannot read"):
        load_logins(tmp_path / "nope", {})


async def test_the_command_announces_what_its_host_allows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cloud = FakeCloud()
    _, identity = await connected(cloud)
    identity.save(tmp_path / "id.json")
    (tmp_path / "logins.yaml").write_text(LOGINS)
    monkeypatch.setenv("BILLING_TOKEN", "x")
    real = httpx.AsyncClient
    monkeypatch.setattr(
        cli.httpx, "AsyncClient", lambda **kw: real(transport=cloud.transport(), base_url=kw.get("base_url", ""))
    )

    async def pull_once(link: Any, *_: object, **kw: Any) -> None:
        link._clock = lambda: cloud.now
        await link.pull_config()
        assert kw["allow_post"] is bool(kw["logins"])

    monkeypatch.setattr(cli, "run", pull_once)
    base = ["run", "--cloud", "https://cloud.test", "--identity", str(tmp_path / "id.json")]
    await cli.amain(base)
    assert "http-rules" in cloud.probes.split(",")
    assert not {"http-post", "http-logins"} & set(cloud.probes.split(","))
    await cli.amain([*base, "--allow-post", "--logins", str(tmp_path / "logins.yaml")])
    assert {"http-rules", "http-post", "http-logins"} <= set(cloud.probes.split(","))

    with pytest.raises(SystemExit):
        await cli.amain([*base, "--logins", str(tmp_path / "nope")])
    assert "cannot read" in capsys.readouterr().err
