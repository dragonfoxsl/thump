"""What an HTTP probe sends, and what its answer must look like.

One format everywhere: the keys below are what a connector receives from Cloud
and what Cloud stores; the YAML config uses the same names (config.py).

    expect_status    "200, 204, 300-399"
    max_seconds      2.5: the whole answer must be in by then
    method           GET, HEAD, OPTIONS or POST
    headers          {"Accept": "application/json"}
    body             what a POST sends
    login            the name of a login kept on the connector's host (connector/logins.py)
    expect_headers   ["content-type contains json"]
    expect_json      {"status": "ok"}: these values must be in the answer
    json_rules       ["queue.depth < 100"]

Failure reasons name the rule that failed and never quote the answer: results
leave the network, and what a service answers must not.
"""

from __future__ import annotations

import json
import math
import operator
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, fields
from typing import Any, NoReturn

import httpx

# What a connector announces next to the URL schemes it can probe. An older one
# would ignore the rules, and a check that should fail would stay up.
RULES = "http-rules"
POST = "http-post"  # its host allows POST
LOGINS = "http-logins"  # its host has logins
FEATURES = frozenset({RULES, POST, LOGINS})

# Nothing that changes or deletes: this is a monitor.
METHODS = ("GET", "HEAD", "OPTIONS", "POST")
MAX_RULES_BYTES = 8192  # all rules of one check, as JSON
MAX_ANSWER = 1024 * 1024  # bytes read of an answer that must be JSON
MAX_SECONDS = 300
MAX_LINES = 20  # headers, or rules of one kind
MAX_DEPTH = 20

_TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]{1,100}")
_LOGIN = re.compile(r"[A-Za-z0-9_.-]{1,64}")
# They would change where a request goes or how it is read, not what it says.
_RESERVED_HEADERS = frozenset(
    "host content-length transfer-encoding connection upgrade te trailer expect"
    " x-http-method x-http-method-override x-method-override".split()
)

_KEY = r'(?:"(?:[^"\\]|\\.)*"|[^\s."\[\]=!<>]+)'
_PATH = re.compile(rf"(?:{_KEY}|\[\d{{1,9}}\])(?:\.{_KEY}|\[\d{{1,9}}\])*")
_STEP = re.compile(rf"\[(\d+)\]|({_KEY})")
_RULE = re.compile(r"\s*(==|=|!=|<=|>=|<|>|(?<=\s)(?:contains|exists|missing)(?=\s|$))\s*(.*)", re.DOTALL)
_ORDER: dict[str, Callable[[Any, Any], bool]] = {
    "<": operator.lt,
    "<=": operator.le,
    ">": operator.gt,
    ">=": operator.ge,
}
_NOTHING: Any = object()


# Status codes ----------------------------------------------------------------


def parse_status(text: str) -> tuple[tuple[int, int], ...]:
    """ "200, 300-399" -> ((200, 200), (300, 399))"""
    ranges = []
    for part in text.split(","):
        found = re.fullmatch(r"\s*([1-5][0-9]{2})(?:\s*-\s*([1-5][0-9]{2}))?\s*", part, re.ASCII)
        if found is None or int(found[2] or found[1]) < int(found[1]):
            raise ValueError("expect_status must list codes from 100 to 599 or ranges of them, like 200, 204, 300-399")
        ranges.append((int(found[1]), int(found[2] or found[1])))
    if len(ranges) > MAX_LINES:
        raise ValueError(f"expect_status can list at most {MAX_LINES} codes or ranges")
    return tuple(ranges)


def _status_text(ranges: tuple[tuple[int, int], ...]) -> str:
    return ", ".join(str(low) if low == high else f"{low}-{high}" for low, high in ranges)


# JSON ------------------------------------------------------------------------


def _no_constant(name: str) -> NoReturn:
    raise ValueError(f"{name} is not JSON")


def _load(text: str | bytes) -> Any:
    """json.loads, without NaN and Infinity. ValueError also if it is nested too deeply."""
    try:
        return json.loads(text, parse_constant=_no_constant)
    except RecursionError:
        raise ValueError("nested too deeply") from None


def _check_value(value: Any, depth: int = 0) -> None:
    """Refuse what cannot be written as JSON again, or stored: YAML also has dates, sets and infinity."""
    if depth > MAX_DEPTH:
        raise ValueError(f"can be nested at most {MAX_DEPTH} levels deep")
    if isinstance(value, dict):
        for k, v in value.items():
            if type(k) is not str:
                raise ValueError(f"has a key that is not text: {k!r}")
            _check_value(k)
            _check_value(v, depth + 1)
    elif isinstance(value, list):
        for v in value:
            _check_value(v, depth + 1)
    elif isinstance(value, str):
        if "\0" in value or any("\ud800" <= c <= "\udfff" for c in value):
            raise ValueError("must be plain text")
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("has a number that is too large")
    elif value is not None and type(value) not in (bool, int):
        raise ValueError(f"has a value that is not JSON: {value!r}")


def _number(value: Any) -> bool:
    return type(value) in (int, float)


def _same(a: Any, b: Any) -> bool:
    """Equal as JSON. In Python, 1 == True."""
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_same(v, b[k]) for k, v in a.items())
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(map(_same, a, b))
    return (type(a) is type(b) or _number(a) and _number(b)) and bool(a == b)


def _shown(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=False)
    return text if len(text) <= 80 else text[:79] + "…"


def _at(path: str, step: str | int) -> str:
    if isinstance(step, int):
        return f"{path}[{step}]"
    name = step if re.fullmatch(_KEY, step) and not step.startswith('"') else json.dumps(step, ensure_ascii=False)
    return f"{path}.{name}" if path else name


def difference(expected: Any, found: Any, path: str = "") -> str | None:
    """Where `found` lacks what `expected` asks for. Objects may have more fields;
    a list must have the same items in the same order, so that [] means empty."""
    where = path or "the answer"
    if isinstance(expected, dict):
        if not isinstance(found, dict):
            return f"{where} is not an object"
        for k, v in expected.items():
            if k not in found:
                return f"{_at(path, k)} is missing"
            if (problem := difference(v, found[k], _at(path, k))) is not None:
                return problem
        return None
    if isinstance(expected, list):
        if not isinstance(found, list):
            return f"{where} is not a list"
        if len(expected) != len(found):
            return f"{where} does not have {len(expected)} item{'' if len(expected) == 1 else 's'}"
        problems = (difference(e, f, f"{path}[{i}]") for i, (e, f) in enumerate(zip(expected, found, strict=True)))
        return next((p for p in problems if p is not None), None)
    return None if _same(expected, found) else f"{where} is not {_shown(expected)}"


# Rules: "queue.depth < 100" -----------------------------------------------------


@dataclass(frozen=True, slots=True)
class Rule:
    text: str
    path: tuple[str | int, ...]
    op: str
    value: Any = None

    def holds(self, found: Any) -> bool:
        """`found` is _NOTHING if the answer lacks it. Then only "missing" holds,
        so a renamed field cannot make "status != failed" pass."""
        if self.op == "missing" or found is _NOTHING:
            return self.op == "missing" and found is _NOTHING
        match self.op:
            case "exists":
                return True
            case "=":
                return _same(found, self.value)
            case "!=":
                return not _same(found, self.value)
            case "contains" if isinstance(found, str):
                return isinstance(self.value, str) and self.value in found
            case "contains":
                return isinstance(found, list) and any(_same(v, self.value) for v in found)
        return _number(found) and _ORDER[self.op](found, self.value)

    def holds_in(self, answer: Any) -> bool:
        for step in self.path:
            if isinstance(step, int) and isinstance(answer, list) and step < len(answer):
                answer = answer[step]
            elif isinstance(step, str) and isinstance(answer, dict) and step in answer:
                answer = answer[step]
            else:
                return self.holds(_NOTHING)
        return self.holds(answer)

    def holds_for(self, headers: httpx.Headers) -> bool:
        text = headers.get(str(self.path[0]))
        if text is None:
            return self.holds(_NOTHING)
        if self.op not in _ORDER:
            return self.holds(text)
        try:
            return self.holds(float(text))
        except ValueError:
            return False


def _rule(text: object, name: re.Pattern[str], example: str) -> tuple[Rule, str, str]:
    """The rule without its path, and the text before and after the operator."""
    if type(text) is not str:
        raise ValueError(f"must be a rule like {example}, got {text!r}")
    text = text.strip()
    start = name.match(text)
    rest = _RULE.fullmatch(text, start.end()) if start else None
    if start is None or rest is None:
        raise ValueError(f"cannot read {_shown(text)}. Write it like {example}")
    op, raw = {"==": "="}.get(rest[1], rest[1]), rest[2]
    if op in ("exists", "missing"):
        if raw:
            raise ValueError(f"nothing may follow {op!r} in {_shown(text)}")
        return Rule(text, (), op), start[0], raw
    if not raw:
        raise ValueError(f"no value to compare with in {_shown(text)}")
    try:
        value = _load(raw)
        _check_value(value)
    except ValueError:
        if raw[0] in '"{[':
            raise ValueError(f"the value in {_shown(text)} is not valid JSON") from None
        value = raw  # status = ok
    if op in _ORDER and not _number(value):
        raise ValueError(f"{op} compares numbers, in {_shown(text)}")
    if op == "contains" and isinstance(value, dict | list):
        raise ValueError(f"contains looks for one value, in {_shown(text)}")
    return Rule(text, (), op, value), start[0], raw


def _json_rule(text: object) -> Rule:
    rule, path, _ = _rule(text, _PATH, "queue.depth < 100")
    steps: list[str | int] = []
    for index, key in _STEP.findall(path):
        try:
            steps.append(int(index) if index else json.loads(key) if key.startswith('"') else key)
        except ValueError:
            raise ValueError(f"the name in {_shown(rule.text)} is not valid") from None
    return Rule(rule.text, tuple(steps), rule.op, rule.value)


def _header_rule(text: object) -> Rule:
    rule, name, raw = _rule(text, _TOKEN, "content-type contains json")
    # Headers are text: in "x-version = 3", 3 is not a number.
    value = rule.value if rule.op in _ORDER or isinstance(rule.value, str) else raw
    return Rule(rule.text, (name,), rule.op, value)


# All of a check's rules ---------------------------------------------------------


@dataclass(frozen=True, slots=True)
class HttpRules:
    """Built by `parse_rules`. The defaults are a plain GET."""

    status: tuple[tuple[int, int], ...] = ()  # empty: Check.expect_status
    max_seconds: float | None = None
    method: str = "GET"
    # Can hold a password, so neither may end up in a log.
    headers: tuple[tuple[str, str], ...] = field(default=(), repr=False)
    body: str | None = field(default=None, repr=False)
    login: str | None = None
    expect_headers: tuple[Rule, ...] = ()
    expect_json: str | None = None  # as text, so that rules can be compared
    json_rules: tuple[Rule, ...] = ()
    # Why these rules cannot be followed. Then the check fails with this reason.
    problem: str | None = None

    def __bool__(self) -> bool:
        return self != HttpRules()

    @property
    def reads_answer(self) -> bool:
        return self.expect_json is not None or bool(self.json_rules)

    def as_dict(self) -> dict[str, Any]:
        """What `parse_rules` takes, with only the rules that were set."""
        found: dict[str, Any] = {
            "expect_status": _status_text(self.status) or None,
            "max_seconds": self.max_seconds,
            "method": self.method if self.method != "GET" else None,
            "headers": dict(self.headers) or None,
            "body": self.body,
            "login": self.login,
            "expect_headers": [r.text for r in self.expect_headers] or None,
            "expect_json": None if self.expect_json is None else json.loads(self.expect_json),
            "json_rules": [r.text for r in self.json_rules] or None,
        }
        return {k: v for k, v in found.items() if v is not None}

    def request(self) -> dict[str, Any]:
        """What httpx needs besides the URL."""
        headers = httpx.Headers(list(self.headers))
        if self.reads_answer:
            headers.setdefault("Accept-Encoding", "identity")
        if self.body is not None and "content-type" not in headers:
            try:
                _load(self.body)
                headers["Content-Type"] = "application/json"
            except ValueError:
                headers["Content-Type"] = "text/plain; charset=utf-8"
        return {"method": self.method, "headers": headers, "content": self.body}

    async def judge(self, answer: httpx.Response, expect_status: int) -> tuple[bool, str]:
        """Whether the answer is good, and in words what was found."""
        ranges = self.status or ((expect_status, expect_status),)
        detail = f"HTTP {answer.status_code}"
        if not any(low <= answer.status_code <= high for low, high in ranges):
            return False, f"{detail}, expected {_status_text(ranges)}"
        for rule in self.expect_headers:
            if not rule.holds_for(answer.headers):
                return False, f"{detail}, but this header rule failed: {rule.text}"
        if not self.reads_answer:
            return True, detail
        body = bytearray()
        async for chunk in answer.aiter_bytes():
            body += chunk
            if len(body) > MAX_ANSWER:
                return False, f"{detail}, but the answer is over 1 MB, too long to check its JSON"
        try:
            found = _load(bytes(body))
        except ValueError:
            return False, f"{detail}, but the answer is not JSON"
        if self.expect_json is not None:
            problem = difference(json.loads(self.expect_json), found)
            if problem is not None:
                return False, f"{detail}, but in the JSON {problem}"
        for rule in self.json_rules:
            if not rule.holds_in(found):
                return False, f"{detail}, but this JSON rule failed: {rule.text}"
        return True, detail


def parse_headers(raw: object) -> tuple[tuple[str, str], ...]:
    if not isinstance(raw, Mapping):
        raise ValueError("headers must map names to values")
    if len(raw) > MAX_LINES:
        raise ValueError(f"headers can have at most {MAX_LINES} entries")
    seen: set[str] = set()
    for name, value in raw.items():
        if type(name) is not str or not _TOKEN.fullmatch(name):
            raise ValueError(f"headers: {name!r} is not a header name")
        if name.lower() in _RESERVED_HEADERS:
            raise ValueError(f"headers: {name} cannot be set")
        if name.lower() in seen:
            raise ValueError(f"headers: {name} is there twice")
        seen.add(name.lower())
        # The value may be a password: do not repeat it.
        if type(value) is not str or not re.fullmatch(r"[\x21-\x7e](?:[\x20-\x7e]*[\x21-\x7e])?", value):
            raise ValueError(f"headers: the value of {name} must be plain text on one line; quote a number")
    return tuple(raw.items())


def _lines(raw: object, key: str, parse: Callable[[object], Rule]) -> tuple[Rule, ...]:
    if not isinstance(raw, list):
        raise ValueError(f"{key} must be a list of rules")
    if len(raw) > MAX_LINES:
        raise ValueError(f"{key} can have at most {MAX_LINES} rules")
    try:
        return tuple(parse(text) for text in raw)
    except ValueError as e:
        raise ValueError(f"{key}: {e}") from None


def parse_rules(raw: object) -> HttpRules:
    """ValueError says what is wrong. A key that is not known is refused, because
    ignoring a rule would call a service healthy that is not."""
    if not isinstance(raw, Mapping):
        raise ValueError("the HTTP rules must be an object")
    known = {"expect_status"} | {f.name for f in fields(HttpRules)} - {"status", "problem"}
    if unknown := [str(k)[:40] for k in raw if k not in known]:
        raise ValueError(f"unknown HTTP rule {unknown[0]!r}")
    raw = {k: v for k, v in raw.items() if v is not None}
    try:
        _check_value(dict(raw))
    except ValueError as e:
        raise ValueError(f"a rule {e}") from None
    if len(json.dumps(raw).encode()) > MAX_RULES_BYTES:
        raise ValueError(f"the HTTP rules of one check can take at most {MAX_RULES_BYTES // 1024} KB")

    status = raw.get("expect_status", "")
    if type(status) is not str:
        raise ValueError("expect_status must be text like 200, 204, 300-399")
    seconds = raw.get("max_seconds")
    if seconds is not None and not (_number(seconds) and 0.1 <= seconds <= MAX_SECONDS):
        raise ValueError(f"max_seconds must be a number from 0.1 to {MAX_SECONDS}")
    method = raw.get("method", "GET")
    if method not in METHODS:
        raise ValueError(f"method must be one of {', '.join(METHODS)}")
    body = raw.get("body")
    if body is not None and (type(body) is not str or method != "POST"):
        raise ValueError("body must be text, and only POST can send one")
    login = raw.get("login")
    if login is not None and (type(login) is not str or not _LOGIN.fullmatch(login)):
        raise ValueError("login must be a name of letters, digits, dots, dashes and underscores")
    rules = HttpRules(
        status=parse_status(status) if "expect_status" in raw else (),
        max_seconds=seconds,
        method=method,
        headers=parse_headers(raw.get("headers", {})),
        body=body,
        login=login,
        expect_headers=_lines(raw.get("expect_headers", []), "expect_headers", _header_rule),
        expect_json=json.dumps(raw["expect_json"], ensure_ascii=False) if "expect_json" in raw else None,
        json_rules=_lines(raw.get("json_rules", []), "json_rules", _json_rule),
    )
    if method == "HEAD" and rules.reads_answer:
        raise ValueError("an answer to HEAD has no body, so its JSON cannot be checked")
    return rules
