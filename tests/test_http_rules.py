import asyncio
import gzip
import json

import httpx
import pytest

from thump.config import ConfigError, parse_config
from thump.http_rules import MAX_ANSWER, HttpRules, difference, parse_rules
from thump.scheduler import Scheduler

ENV = {"THUMP_SECRET": "test-secret-at-least-16-chars", "TOKEN": "s3cret"}


def config(rules: str, url: str = "http://10.0.0.5/"):
    text = "server: {secret: ${THUMP_SECRET}}\nchecks:\n  - name: api\n    type: probe\n    interval: 60s\n"
    lines = "".join(f"    {line}\n" for line in rules.strip().splitlines())
    return parse_config(f"{text}    url: {url}\n{lines}", ENV)


async def observe(rules: str, answer, url: str = "http://10.0.0.5/") -> tuple[bool, str]:
    handler = answer if callable(answer) else lambda _r: answer
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        cfg = config(rules, url)
        return await Scheduler(cfg, None, client).observe(cfg.checks[0])


# Status codes


@pytest.mark.parametrize(
    ("expect", "code", "expected"),
    [
        ("204", 204, None),
        ("204", 200, "HTTP 200, expected 204"),
        ("200, 204, 300-399", 302, None),
        ("[200, 204]", 204, None),
        ("[200, 300-399]", 399, None),
        ("200,300 - 399", 404, "HTTP 404, expected 200, 300-399"),
    ],
)
async def test_status_codes(expect, code, expected):
    found = await observe(f"expect_status: {expect}", httpx.Response(code))
    assert found == (expected is None, expected or f"HTTP {code}")


@pytest.mark.parametrize("expect", ["20", "'200,'", "600", "99-200", "300-200", "true", "[]", "[200, true]", "{a: 1}"])
def test_bad_status_codes_are_refused(expect):
    with pytest.raises(ConfigError, match="expect_status"):
        config(f"expect_status: {expect}")


# The request


async def test_a_plain_check_sends_what_it_always_did():
    seen = []
    await observe("", lambda r: (seen.append(r), httpx.Response(200))[1])
    plain = httpx.AsyncClient().build_request("GET", "http://10.0.0.5/")
    assert (seen[0].method, dict(seen[0].headers)) == ("GET", dict(plain.headers))


async def test_method_headers_and_body():
    seen = []

    def answer(r):
        seen.append(r)
        return httpx.Response(200)

    await observe("method: POST\nheaders: {Authorization: 'Bearer ${TOKEN}'}\nbody: '{\"a\": 1}'", answer)
    await observe("method: POST\nbody: hello", answer)
    await observe("method: POST\nbody: '{}'\nheaders: {content-type: text/csv}", answer)
    await observe("method: HEAD", answer)
    assert [r.method for r in seen] == ["POST", "POST", "POST", "HEAD"]
    assert seen[0].headers["authorization"] == "Bearer s3cret" and seen[0].content == b'{"a": 1}'
    types = [r.headers.get("content-type") for r in seen]
    assert types == ["application/json", "text/plain; charset=utf-8", "text/csv", None]


def test_secrets_stay_out_of_logs():
    assert "s3cret" not in repr(config("headers: {Authorization: '${TOKEN}'}").checks[0])
    with pytest.raises(ConfigError) as e:
        config('headers: {X-Key: "${TOKEN}\\nX-Other: 1"}')
    assert "s3cret" not in str(e.value)


# Response headers


@pytest.mark.parametrize(
    ("rule", "holds"),
    [
        ("content-type contains json", True),
        ("Content-Type = application/json", True),
        ("content-type == text/html", False),
        ("content-type != text/html", True),
        ("x-version = 3", True),
        ("x-version contains 3", True),
        ("x-version < 4", True),
        ("x-version >= 4", False),
        ("content-type > 1", False),
        ("etag exists", False),
        ("etag missing", True),
        ("etag != a", False),
        ("x-version missing", False),
        ("x-contains contains 5", True),
    ],
)
async def test_header_rules(rule, holds):
    headers = {"content-type": "application/json", "x-version": "3", "x-contains": "15"}
    ok, detail = await observe(f"expect_headers: ['{rule}']", httpx.Response(200, headers=headers))
    assert (ok, detail) == (holds, "HTTP 200" if holds else f"HTTP 200, but this header rule failed: {rule}")


# JSON

ANSWER = {
    "status": "ok",
    "ready": True,
    "queue": {"depth": 7, "names": ["a", "b"]},
    "nodes": [{"up": True, "id": 1}, {"up": False, "id": 2}],
    "errors": [],
    "a.b": {"x y": None},
    "secret": "do not tell",
}


@pytest.mark.parametrize(
    ("rule", "holds"),
    [
        ("status = ok", True),
        ('status == "ok"', True),
        ("status contains k", True),
        ("status contains 1", False),
        ("status > 1", False),
        ("ready = true", True),
        ("ready = 1", False),
        ("ready < 5", False),
        ("queue.depth<100", True),
        ("queue.depth <= 7.0", True),
        ("queue.depth > 7", False),
        ('queue.depth = "7"', False),
        ("queue.names contains b", True),
        ("queue.names[1] = b", True),
        ("queue.names[2] exists", False),
        ("nodes[0].up = true", True),
        ("nodes.up = true", False),
        ("errors = []", True),
        ("nodes = []", False),
        ("nodes[0] = {\"id\": 1, \"up\": true}", True),
        ("nope missing", True),
        ("status missing", False),
        ("nope != failed", False),
        ('"a.b"."x y" exists', True),
        ('"a.b"."x y" = null', True),
    ],
)
async def test_json_rules(rule, holds):
    ok, detail = await observe(f"json_rules: [{json.dumps(rule)}]", httpx.Response(200, json=ANSWER))
    assert (ok, detail) == (holds, "HTTP 200" if holds else f"HTTP 200, but this JSON rule failed: {rule}")


async def test_a_rule_can_look_into_a_list():
    assert (await observe("json_rules: ['[1].id = 2']", httpx.Response(200, json=ANSWER["nodes"])))[0]


@pytest.mark.parametrize(
    ("expected", "problem"),
    [
        ({"status": "ok"}, None),
        ({}, None),
        ({"queue": {"depth": 7.0}, "nodes": [{"up": True}, {"id": 2}]}, None),
        ({"status": "down"}, 'status is not "down"'),
        ({"ready": 1}, "ready is not 1"),
        ({"queue": {"max": 1}}, "queue.max is missing"),
        ({"errors": [{}]}, "errors does not have 1 item"),
        ({"nodes": []}, "nodes does not have 0 items"),
        ({"nodes": [{}, {"up": True}]}, "nodes[1].up is not true"),
        ({"status": {}}, "status is not an object"),
        ({"status": []}, "status is not a list"),
        ({"a.b": {"x y": 1}}, '"a.b"."x y" is not 1'),
        ([], "the answer is not a list"),
    ],
)
async def test_expected_json(expected, problem):
    assert difference(expected, ANSWER) == problem
    ok, detail = await observe(f"expect_json: {json.dumps(expected)}", httpx.Response(200, json=ANSWER))
    assert (ok, detail) == (problem is None, f"HTTP 200, but in the JSON {problem}" if problem else "HTTP 200")
    assert "do not tell" not in detail


@pytest.mark.parametrize("body", [b"", b"<html>", b"NaN", b"\xff\xfe\xff", b"[" * 200_000])
async def test_what_is_not_json_fails(body):
    found = await observe("json_rules: [a exists]", httpx.Response(200, content=body))
    assert found == (False, "HTTP 200, but the answer is not JSON")


async def test_an_endless_answer_is_cut_off():
    async def drip():
        while True:
            yield b" " * 100_000

    found = await observe("expect_json: {}", httpx.Response(200, content=drip()))
    assert found == (False, "HTTP 200, but the answer is over 1 MB, too long to check its JSON")
    packed = httpx.Response(200, headers={"content-encoding": "gzip"}, content=gzip.compress(b" " * MAX_ANSWER * 2))
    assert not (await observe("expect_json: {}", packed))[0]


async def test_the_body_is_read_only_if_a_rule_needs_it():
    async def unread():
        raise AssertionError("read the body")
        yield b""

    assert (await observe("expect_status: 200-299", httpx.Response(200, content=unread())))[0]
    assert not (await observe("json_rules: [a exists]", httpx.Response(500, content=unread())))[0]


# Time


async def test_slow_answers():
    async def slow(_r):
        await asyncio.sleep(5)

    found = await observe("max_response_time: 1s", slow)
    assert found == (False, "Too slow: no full answer within 1s")

    async def drip():
        while True:
            yield b" "
            await asyncio.sleep(0.05)

    found = await observe("timeout: 1s\nexpect_json: {}", httpx.Response(200, content=drip()))
    assert found == (False, "Too slow: no full answer within 1s")


# What is refused


@pytest.mark.parametrize(
    ("rules", "says"),
    [
        ("max_response_time: 11s", "must not be longer than timeout"),
        ("max_response_time: 2", "must be a duration"),
        ("method: DELETE", "method must be one of GET, HEAD, OPTIONS, POST"),
        ("body: x", "only POST can send one"),
        ("method: HEAD\nexpect_json: {}", "an answer to HEAD has no body"),
        ("headers: [a]", "headers must map"),
        ("headers: {'a b': c}", "is not a header name"),
        ("headers: {Host: other}", "Host cannot be set"),
        ("headers: {a: b, A: c}", "A is there twice"),
        ("headers: {a: 1}", "quote a number"),
        ("expect_headers: a exists", "expect_headers must be a list"),
        ("expect_headers: [a]", "cannot read"),
        ("json_rules: [1]", "must be a rule"),
        ("json_rules: [a..b exists]", "cannot read"),
        ("json_rules: [a exists now]", "nothing may follow"),
        ("json_rules: ['a =']", "no value to compare"),
        ("json_rules: ['a = {b']", "not valid JSON"),
        ("json_rules: [a < b]", "compares numbers"),
        ("json_rules: ['a contains [1]']", "looks for one value"),
        ("json_rules: ['\"\\x\" exists']", "is not valid"),
        ("expect_json: {1: 2}", "a key that is not text"),
        ("expect_json: {a: 2026-01-01}", "not JSON"),
        ("expect_json: {a: .inf}", "too large"),
        ('expect_json: {a: "\\0"}', "plain text"),
        (f"expect_json: {'[' * 25 + ']' * 25}", "nested"),
        (f"expect_json: {'a' * 9000}", "at most 8 KB"),
        ("json_rules: [" + "a exists, " * 21 + "]", "at most 20 rules"),
        ("expect_status: [" + "200, " * 21 + "]", "at most 20 codes"),
        ("headers: {" + "".join(f"a{i}: b, " for i in range(21)) + "}", "at most 20 entries"),
        ("login: billing", "unknown key 'login'"),
    ],
)
def test_bad_rules_are_fatal(rules, says):
    with pytest.raises(ConfigError) as e:
        config(rules)
    assert says in str(e.value)


def test_rules_are_for_http_only():
    with pytest.raises(ConfigError, match="json_rules is only valid for http and https urls"):
        config("json_rules: [a exists]", "tcp://10.0.0.5:22")


def test_rules_survive_being_stored():
    raw = {
        "expect_status": "200, 300-399",
        "max_seconds": 0.5,
        "method": "POST",
        "headers": {"X-A": "b"},
        "body": "{}",
        "login": "billing",
        "expect_headers": ["etag exists"],
        "expect_json": {"z": [1.0, None], "a": "é"},
        "json_rules": ["a = é"],
    }
    rules = parse_rules(raw)
    assert rules.as_dict() == raw and parse_rules(json.loads(json.dumps(rules.as_dict()))) == rules
    assert parse_rules({}).as_dict() == {} and not parse_rules({"method": "GET"})
    assert rules and rules != HttpRules()


@pytest.mark.parametrize(
    "raw",
    [[], {"new_rule": 1}, {"expect_status": 200}, {"max_seconds": True}, {"max_seconds": 0}, {"login": "a b"}, {1: 2}],
)
def test_what_cloud_must_not_send(raw):
    with pytest.raises(ValueError):
        parse_rules(raw)
