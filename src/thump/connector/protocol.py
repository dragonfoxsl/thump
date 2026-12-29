"""The connector link: how a connector proves who it is on every request.

Thump Cloud verifies with exactly this code; `verify` is here so the protocol
is fully specified and testable in the open. See docs/connector.md.

Every request carries four headers:

  X-Thump-Connector   connector id issued at enrollment
  X-Thump-Timestamp   unix seconds when the request was signed
  X-Thump-Seq         strictly increasing integer (writes only)
  X-Thump-Signature   base64url Ed25519 signature over canonical_bytes()

A config pull also carries X-Thump-Probes, the URL schemes this connector can
probe and the kinds of HTTP rules it follows, and X-Thump-Version, the build it runs. Neither is signed: Cloud uses the
first only to refuse checks that the connector could not run, and the second
only to show which connectors are due for an update.

The signature covers the method, the path, the connector id, the sequence, the
timestamp and a SHA-256 of the body, so no part of a request can be swapped
without breaking it. The private key never leaves the connector host.
"""

from __future__ import annotations

import base64
import hashlib
from dataclasses import dataclass

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

VERSION = "THUMP-CONNECTOR-V1"

H_CONNECTOR = "X-Thump-Connector"
H_TIMESTAMP = "X-Thump-Timestamp"
H_SEQ = "X-Thump-Seq"
H_SIGNATURE = "X-Thump-Signature"
H_PROBES = "X-Thump-Probes"
H_VERSION = "X-Thump-Version"

# How far a request's timestamp may sit from the server clock. Wide enough for
# a host without perfect NTP, narrow enough that a captured request goes stale.
MAX_SKEW_SECONDS = 300


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def unb64url(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def canonical_bytes(method: str, path: str, connector_id: str, seq: int, timestamp: int, body: bytes) -> bytes:
    return "\n".join(
        [
            VERSION,
            method.upper(),
            path,
            connector_id,
            str(seq),
            str(timestamp),
            hashlib.sha256(body).hexdigest(),
        ]
    ).encode("utf-8")


def public_key_text(key: Ed25519PrivateKey) -> str:
    raw = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    return b64url(raw)


def load_public_key(text: str) -> Ed25519PublicKey:
    raw = unb64url(text)
    if len(raw) != 32:
        raise ValueError("Ed25519 public key must be 32 bytes")
    return Ed25519PublicKey.from_public_bytes(raw)


@dataclass(frozen=True, slots=True)
class SignedHeaders:
    connector_id: str
    timestamp: int
    seq: int
    signature: str

    def as_dict(self) -> dict[str, str]:
        return {
            H_CONNECTOR: self.connector_id,
            H_TIMESTAMP: str(self.timestamp),
            H_SEQ: str(self.seq),
            H_SIGNATURE: self.signature,
        }


def sign(
    key: Ed25519PrivateKey,
    *,
    method: str,
    path: str,
    connector_id: str,
    seq: int,
    timestamp: int,
    body: bytes,
) -> SignedHeaders:
    sig = key.sign(canonical_bytes(method, path, connector_id, seq, timestamp, body))
    return SignedHeaders(connector_id, timestamp, seq, b64url(sig))


def verify(
    public_key: Ed25519PublicKey,
    *,
    method: str,
    path: str,
    connector_id: str,
    seq: int,
    timestamp: int,
    body: bytes,
    signature: str,
) -> bool:
    try:
        public_key.verify(unb64url(signature), canonical_bytes(method, path, connector_id, seq, timestamp, body))
    except (InvalidSignature, ValueError):
        return False
    return True
