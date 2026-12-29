"""A stand-in for Thump Cloud's connector API, verifying requests exactly as
Cloud does (thump.connector.protocol.verify), as an httpx transport."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

import httpx

from thump.connector import protocol


@dataclass
class FakeCloud:
    now: float = 1_800_000_000.0
    tokens: set[str] = field(default_factory=lambda: {"boot"})
    keys: dict[str, str] = field(default_factory=dict)
    last_seq: dict[str, int] = field(default_factory=dict)
    revoked: set[str] = field(default_factory=set)
    checks: list[dict[str, Any]] = field(default_factory=list)
    received: list[dict[str, Any]] = field(default_factory=list)
    down: bool = False
    lose_next_response: bool = False
    fail_next_with: int | None = None
    forget_connectors: bool = False
    probes: str = ""  # what the last config pull announced

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=self.transport(), base_url="http://cloud.test")

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("unreachable", request=request)
        if self.fail_next_with is not None:
            status, self.fail_next_with = self.fail_next_with, None
            return httpx.Response(status)
        response = self._route(request)
        if self.lose_next_response:
            self.lose_next_response = False
            raise httpx.ReadTimeout("lost", request=request)
        return response

    def _route(self, request: httpx.Request) -> httpx.Response:
        body = request.read()
        if request.url.path == "/v1/connector/enroll":
            payload = json.loads(body)
            if payload["token"] not in self.tokens:
                return httpx.Response(401, json={"detail": "unauthorized"})
            self.tokens.discard(payload["token"])
            cid = "con_" + hashlib.sha256(payload["public_key"].encode()).hexdigest()[:8]
            self.keys[cid] = payload["public_key"]
            return httpx.Response(201, json={"connector_id": cid, "org_id": "org_1"})

        h = request.headers
        cid = h.get(protocol.H_CONNECTOR, "")
        if self.forget_connectors or cid not in self.keys:
            return httpx.Response(401, json={"detail": "unauthorized"})
        seq, ts = int(h[protocol.H_SEQ]), int(h[protocol.H_TIMESTAMP])
        if abs(ts - self.now) > protocol.MAX_SKEW_SECONDS:
            return httpx.Response(401, json={"detail": "clock skew"})
        ok = protocol.verify(
            protocol.load_public_key(self.keys[cid]),
            method=request.method,
            path=request.url.path,
            connector_id=cid,
            seq=seq,
            timestamp=ts,
            body=body,
            signature=h[protocol.H_SIGNATURE],
        )
        if not ok:
            return httpx.Response(401, json={"detail": "unauthorized"})
        if cid in self.revoked:
            return httpx.Response(401, json={"detail": "revoked"})

        if request.url.path == "/v1/connector/config":
            self.probes = h.get(protocol.H_PROBES, "")
            self.version = h.get(protocol.H_VERSION, "")
            etag = '"' + hashlib.sha256(json.dumps(self.checks).encode()).hexdigest()[:8] + '"'
            if h.get("if-none-match") == etag:
                return httpx.Response(304)
            return httpx.Response(200, json={"checks": self.checks}, headers={"ETag": etag})

        if request.url.path == "/v1/connector/observations":
            last = self.last_seq.get(cid, 0)
            if seq <= last:
                return httpx.Response(409, json={"detail": {"error": "stale sequence", "last_seq": last}})
            self.last_seq[cid] = seq
            payload = json.loads(body)
            if not isinstance(payload.get("observations"), list):
                return httpx.Response(400, json={"detail": "bad request"})
            self.received.extend(payload["observations"])
            return httpx.Response(200, json={"seq": seq, "accepted": len(payload["observations"]), "dropped": 0})
        return httpx.Response(404)
