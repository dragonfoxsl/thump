"""Logins for HTTP checks. They stay on this host: Cloud knows a login only by name.

A file (`--logins`) says what each login sends, and to which URLs:

    billing:
      urls: [https://billing.internal/health]
      headers:
        Authorization: Bearer ${BILLING_TOKEN}

A login goes nowhere else. Otherwise whoever controls the Cloud account could
name it in a check of a server of their own, and read the password there.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import yaml

from thump.config import _expand_env, _UniqueKeyLoader
from thump.http_rules import METHODS, HttpRules, parse_headers, parse_rules
from thump.probes import HTTP_SCHEMES, url_error


class LoginError(Exception):
    """The logins file cannot be used."""


def covers(entry: str, url: str) -> bool:
    """Whether a login for `entry` may go to `url`: the same URL, or anything below one that ends in /."""
    try:  # as httpx reads them, because httpx sends the request
        e, u = httpx.URL(entry), httpx.URL(url)
    except httpx.InvalidURL:
        return False
    if (e.scheme, e.host, e.port) != (u.scheme, u.host, u.port) or u.userinfo:
        return False
    below, path = e.raw_path, u.raw_path.partition(b"?")[0]
    if below == u.raw_path:
        return True
    # /health/../admin is not below /health/. Servers differ in how they read the
    # other ways to write that, so none of them is accepted.
    odd = any(c in path for c in (b"%", b"\\", b";", b"//")) or {b".", b".."} & set(path.split(b"/"))
    return below.endswith(b"/") and b"?" not in below and not odd and path.startswith(below)


@dataclass(frozen=True, slots=True)
class Login:
    urls: tuple[str, ...]
    headers: tuple[tuple[str, str], ...] = field(repr=False)
    methods: tuple[str, ...]


def apply(logins: Mapping[str, Login], url: str, rules: HttpRules) -> HttpRules:
    """The rules with the headers of their login. ValueError if it must not be sent."""
    login = logins.get(rules.login or "")
    if login is None:
        raise ValueError(f"this connector has no login called {rules.login}")
    if not any(covers(entry, url) for entry in login.urls):
        raise ValueError(f"the login {rules.login} is not for this URL. Its urls are set on the connector's host")
    if rules.method not in login.methods:
        raise ValueError(f"the login {rules.login} is not for {rules.method}. That is set on the connector's host")
    names = {name.lower() for name, _ in login.headers}
    return replace(rules, headers=(*(h for h in rules.headers if h[0].lower() not in names), *login.headers))


def _login(name: object, raw: object, env: Mapping[str, str]) -> Login:
    parse_rules({"login": name})
    if not isinstance(raw, dict) or not {"urls", "headers"} <= raw.keys() <= {"urls", "headers", "methods"}:
        raise ValueError("needs urls and headers, and can have methods")
    urls, headers, methods = raw["urls"], raw["headers"], raw.get("methods", ["GET", "HEAD"])
    if not isinstance(urls, list) or not urls or not all(type(u) is str for u in urls):
        raise ValueError("urls must be a list of URLs")
    for u in urls:
        if (problem := url_error(u)) is not None or urlsplit(u).scheme not in HTTP_SCHEMES or "@" in urlsplit(u).netloc:
            raise ValueError(f"urls: {problem or 'only http and https URLs without a user name can be used'}")
    if not isinstance(methods, list) or not methods or not all(m in METHODS for m in methods):
        raise ValueError(f"methods must be a list of {', '.join(METHODS)}")
    if not isinstance(headers, dict) or not headers:
        raise ValueError("headers must map names to values")
    missing: list[str] = []
    # Filled in after the file is read, so that no password can break its YAML.
    filled = {k: _expand_env(v, env, missing) if isinstance(v, str) else v for k, v in headers.items()}
    if missing:
        raise ValueError(missing[0])
    return Login(tuple(urls), parse_headers(filled), tuple(methods))


def load_logins(path: Path, env: Mapping[str, str] | None = None) -> dict[str, Login]:
    try:
        loaded = yaml.load(path.read_text(), Loader=_UniqueKeyLoader)
    except (OSError, ValueError) as e:
        raise LoginError(f"cannot read {path}: {e}") from None
    except yaml.YAMLError as e:
        # Its full message quotes the file, which can hold a password.
        mark = getattr(e, "problem_mark", None)
        raise LoginError(f"{path} is not valid YAML{f', line {mark.line + 1}' if mark else ''}") from None
    if not isinstance(loaded, dict) or not loaded:
        raise LoginError(f"{path} must map login names to their urls and headers")
    logins = {}
    for name, raw in loaded.items():
        try:
            logins[name] = _login(name, raw, os.environ if env is None else env)
        except ValueError as e:
            raise LoginError(f"{path}: {name}: {e}") from None
    return logins
