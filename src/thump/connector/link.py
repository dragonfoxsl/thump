"""Client side of the connector link.

It only ever makes outbound HTTPS requests to Thump Cloud: it opens no port
and accepts no commands, only check definitions.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    load_pem_private_key,
)

from thump.connector import protocol
from thump.connector.version import build_version
from thump.http_rules import RULES
from thump.probes import SCHEMES


class Revoked(Exception):
    """Cloud says this connector's key is revoked. Stop; do not retry."""


class Rejected(Exception):
    """Cloud refused the request for a reason retrying will not fix."""


class NotNow(httpx.HTTPError):
    """Cloud answered, but its refusal says nothing about this connector's key:
    a clock that is off, or a proxy's error page. Handled like an outage."""


@dataclass(frozen=True, slots=True)
class Identity:
    connector_id: str
    key: Ed25519PrivateKey

    def save(self, path: Path) -> None:
        pem = self.key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()).decode()
        data = json.dumps({"connector_id": self.connector_id, "private_key": pem})
        # Owner-only from the first byte: never write the key world-readable.
        # Then swapped in whole, so that a crash cannot leave half a key.
        new = path.with_name(f"{path.name}.new")
        new.unlink(missing_ok=True)
        fd = os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        new.replace(path)

    @classmethod
    def load(cls, path: Path) -> Identity:
        data = json.loads(path.read_text())
        key = load_pem_private_key(data["private_key"].encode(), password=None)
        if not isinstance(key, Ed25519PrivateKey):
            raise ValueError("identity file does not hold an Ed25519 key")
        return cls(data["connector_id"], key)


async def enroll(client: httpx.AsyncClient, bootstrap_token: str, version: str = "proto") -> Identity:
    """Generate a key pair here and register only the public half."""
    key = Ed25519PrivateKey.generate()
    r = await client.post(
        "/v1/connector/enroll",
        json={"token": bootstrap_token, "public_key": protocol.public_key_text(key), "version": version},
    )
    if r.status_code == 429 or r.status_code >= 500:
        r.raise_for_status()
    if r.status_code != 201:
        raise Rejected(f"enrollment refused: HTTP {r.status_code}")
    return Identity(r.json()["connector_id"], key)


class CloudLink:
    def __init__(
        self,
        client: httpx.AsyncClient,
        identity: Identity,
        *,
        clock: Any = time.time,
        features: Iterable[str] = (RULES,),
    ) -> None:
        self._client = client
        self._id = identity
        self._clock = clock
        self._can = ",".join(sorted(SCHEMES.union(features)))
        # Start the sequence from the clock in microseconds so it keeps rising
        # across restarts without storing anything on disk.
        self._seq = int(clock() * 1_000_000)
        # One write in flight at a time: sequence order is send order.
        self._lock = asyncio.Lock()
        self._etag: str | None = None
        self._checks: list[dict[str, Any]] = []

    def _headers(self, method: str, path: str, seq: int, body: bytes) -> dict[str, str]:
        signed = protocol.sign(
            self._id.key,
            method=method,
            path=path,
            connector_id=self._id.connector_id,
            seq=seq,
            timestamp=int(self._clock()),
            body=body,
        )
        return signed.as_dict()

    @staticmethod
    def _raise_for_auth(r: httpx.Response) -> None:
        if r.status_code != 401:
            return
        try:
            detail = r.json()["detail"]
        except (ValueError, KeyError, TypeError):
            detail = None
        if detail == "revoked":
            raise Revoked()
        if detail == "unauthorized":
            raise Rejected("Cloud does not know this connector's key")
        if detail == "clock skew":
            raise NotNow("this host's clock is more than 5 minutes off; correct it and the connector carries on")
        raise NotNow("HTTP 401 that did not come from Thump Cloud")

    async def pull_config(self) -> tuple[bool, list[dict[str, Any]]]:
        """Return (changed, checks). Uses ETag so an unchanged config is a 304."""
        path = "/v1/connector/config"
        headers = self._headers("GET", path, 0, b"") | {
            protocol.H_PROBES: self._can,
            protocol.H_VERSION: build_version(),
        }
        if self._etag:
            headers["If-None-Match"] = self._etag
        r = await self._client.get(path, headers=headers)
        self._raise_for_auth(r)
        if r.status_code == 304:
            return False, self._checks
        r.raise_for_status()
        self._etag = r.headers.get("ETag")
        self._checks = r.json()["checks"]
        return True, self._checks

    def next_seq(self) -> int:
        self._seq += 1
        return self._seq

    async def send(self, observations: list[dict[str, Any]], seq: int) -> dict[str, Any]:
        """Deliver one batch under `seq`, exactly once from Cloud's side.

        The caller freezes a batch and its sequence together and resends the
        same pair after a network error or 5xx (raised as httpx errors). A 409
        whose last_seq equals ours means an earlier attempt landed and only the
        response was lost, so the batch counts as delivered.
        """
        path = "/v1/connector/observations"
        body = json.dumps({"observations": observations}, separators=(",", ":")).encode()
        async with self._lock:
            for _ in range(2):
                headers = self._headers("POST", path, seq, body) | {"Content-Type": "application/json"}
                r = await self._client.post(path, content=body, headers=headers)
                self._raise_for_auth(r)
                if r.status_code == 409:
                    last_seq = int(r.json()["detail"]["last_seq"])
                    if last_seq == seq:
                        return {"seq": seq, "duplicate": True}
                    # Our counter fell behind Cloud's (the clock stepped back
                    # across a restart). Jump past it once and resend.
                    self._seq = max(self._seq, last_seq)
                    seq = self.next_seq()
                    continue
                if r.status_code == 400:
                    raise Rejected("batch rejected as malformed")
                r.raise_for_status()
                result: dict[str, Any] = r.json()
                return result
            raise Rejected("sequence could not be re-synchronized")
