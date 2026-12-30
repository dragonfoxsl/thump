# thump connector

`thump connector` runs thump's own scheduler inside a private network and sends its probe results to **Thump Cloud** (hosted, in beta) over outbound HTTPS. It opens no port, accepts no commands, and only ever runs the probes its checks name: an HTTP request, or one of the [other probe types](../README.md#check-types) (TCP, DNS, TLS expiry, PostgreSQL, Redis). It sends no credential, unless you give it [logins](#logins-for-http-checks) on this host. Self-hosted thump does not need it.

## Run it

Use a [release](https://github.com/dragonfoxsl/thump/releases) by number, so that the connector changes only when you update it.

```sh
# once: creates a key pair here and registers only the public key
docker run --rm -v thump-connector:/var/lib/thump ghcr.io/dragonfoxsl/thump:0.3.0 \
  python -m thump.connector enroll --cloud https://<cloud> --token=<bootstrap token> --identity /var/lib/thump/identity.json

# then, for good
docker run -d --name thump-connector --restart unless-stopped --no-healthcheck -v thump-connector:/var/lib/thump ghcr.io/dragonfoxsl/thump:0.3.0 \
  python -m thump.connector run --cloud https://<cloud> --identity /var/lib/thump/identity.json --allow 10.0.0.0/8
```

`--no-healthcheck` because the image's health check targets the server's port, which a connector does not open.

`--allow` (repeatable, or `THUMP_CONNECTOR_ALLOW=10.0.0.0/8,payments.internal`) limits what this connector will ever probe, whatever Cloud asks for. Without it the connector probes whatever Cloud names, except link-local and cloud metadata addresses (such as `169.254.169.254`), which always need their own entry. Use it: it means even a compromised Cloud account cannot point your connector at other internal hosts. It covers every probe type and matches the host as the check names it: `10.0.0.0/8` allows `tcp://10.0.0.5:22` on any port, but not `payments.internal`, which needs its own entry, also for `dns://`. A check outside the list is reported to Cloud as failed. Other settings: `THUMP_CLOUD_URL`, `THUMP_IDENTITY`, `THUMP_BOOTSTRAP_TOKEN`, `THUMP_LOG_LEVEL`. `--cloud` must be `https://`; plain `http://` works only for a Cloud on the same machine, or with `--insecure-http` (`THUMP_INSECURE_HTTP=1`) on a network you trust.

### POST

HTTP checks send `GET`, `HEAD` or `OPTIONS`. A `POST` can change things in the service it reaches, so whoever controls the Cloud account cannot decide on it alone: checks that send `POST` fail until you start the connector with `--allow-post` (`THUMP_CONNECTOR_ALLOW_POST=1`). Combine it with a narrow `--allow`. No other method is ever sent.

### Logins for HTTP checks

A check can name a login, such as `billing`. What it stands for is in a file on this host, and never leaves it for Cloud:

```yaml
billing:
  urls: [https://billing.internal/health]
  headers:
    Authorization: Bearer ${BILLING_TOKEN}   # from the environment
```

Start the connector with `--logins <file>` (`THUMP_CONNECTOR_LOGINS`), and restart it after a change. In Docker, mount the file and pass the variable: `-v ./logins.yaml:/etc/thump/logins.yaml:ro -e BILLING_TOKEN`. The connector runs as user 10001, which must be able to read the file.

- **`urls`** are the only places the login is sent to. An entry is one exact URL, query included; one that ends in `/` also covers everything below it. Keep them exact: a compromised Cloud account can use a login on every URL you list, though it cannot read the password.
- **`methods`** is optional and defaults to `[GET, HEAD]`. Add `POST` for a login that needs it.

A check that names an unknown login, or one that is not for its URL or method, is reported as failed.

The log gets a line when a probe starts failing, fails for a different reason, or recovers, with the check id, the host and the reason.

If this host's clock is more than 5 minutes off, Cloud refuses its requests. The connector says so in its log, keeps its key and its results, and carries on once the clock is right.

Revoking the connector in Cloud stops it on its next request.

## Update it

Cloud shows which connectors run an older release than the one it was tested with, and names the release to use. Nothing updates by itself: Cloud has no way to change what runs on your host. Stop the connector and start it again with the same options, and `--allow` above all, but the new release:

- **Docker:** `docker stop thump-connector`, then `docker rm thump-connector`, then the second `docker run` command above with the new number after `ghcr.io/dragonfoxsl/thump:`.
- **uv:** the same command with the new release after `--from`, as `'git+https://github.com/dragonfoxsl/thump@<commit>'`. Cloud shows the commit.

Keep the identity file. It is the connector's key, so it needs no new token and keeps its probes. In Docker it is on the volume, which `docker rm` leaves alone.

When it is stopped, the connector sends the results it still holds, for at most 5 seconds.

## Protocol (v1)

This is the whole contract with Cloud, so you can audit or reimplement it. Code: `src/thump/connector/`.

All traffic is HTTPS on 443, initiated by the connector. JSON bodies, UTF-8.

### Enrollment

`POST /v1/connector/enroll` (no signature)

```json
{"token": "<bootstrap token>", "public_key": "<base64url raw Ed25519 public key, 32 bytes>", "version": "0.2.0"}
```

- `201 {"connector_id": "con_…", "org_id": "org_…"}`
- `400` malformed body or key. `401` token unknown, used or expired (indistinguishable on purpose).

The key pair is generated on the connector host. Only the public key is sent.

### Signing every other request

Headers:

| Header | Value |
|---|---|
| `X-Thump-Connector` | connector id |
| `X-Thump-Timestamp` | unix seconds, integer |
| `X-Thump-Seq` | integer; `0` on reads, strictly increasing on writes |
| `X-Thump-Signature` | base64url (no padding) Ed25519 signature of the canonical string |

Canonical string, lines joined with `\n`, no trailing newline:

```
THUMP-CONNECTOR-V1
<METHOD uppercase>
<path, e.g. /v1/connector/observations>
<connector id>
<seq>
<timestamp>
<lowercase hex SHA-256 of the raw body; of the empty string for GET>
```

Server checks, in order: headers present and numeric; timestamp within ±300 s (`401 "clock skew"`); connector exists and signature verifies (`401 "unauthorized"`); connector not revoked (`401 "revoked"`, only after the signature verifies); for writes, `seq` greater than the last accepted (`409 {"detail": {"error": "stale sequence", "last_seq": N}}`).

On `401`, only `"unauthorized"` and `"revoked"` are final. Treat `"clock skew"`, and any 401 that is not this JSON, as an outage: keep the key and the results, and retry.

### Sequence numbers

- Start from the clock in microseconds, so the counter keeps rising across restarts without being stored.
- Allocate a sequence when a batch is *frozen*, and resend the same batch with the same sequence after any network error or 5xx.
- On `409` where `last_seq == seq`: an earlier attempt landed and only the response was lost; treat the batch as delivered.
- On `409` where `last_seq > seq`: the counter fell behind (clock stepped back). Set the counter past `last_seq`, re-sign and resend once.
- Only one write in flight at a time.

### Config pull

`GET /v1/connector/config` (signed, seq `0`), with `If-None-Match` from the previous response.

- `304` unchanged.
- `200` with `ETag` and:

```json
{"checks": [{"id": "chk_…", "url": "http://10.0.0.5/health", "interval_seconds": 30,
             "timeout_seconds": 5, "expect_status": 200, "failure_threshold": 2,
             "http": {"json_rules": ["queue.depth < 100"]}}]}
```

The scheme of `url` decides the kind of probe: `http`, `https`, `tcp`, `dns`, `tls`, `postgres`, `redis` or `rediss`. `expect_status` matters only for the first two.

`http` is there only for an HTTP check with rules beyond `expect_status`. All of its keys are optional:

| Key | Value |
|---|---|
| `expect_status` | text such as `200, 204, 300-399`; takes the place of the number above |
| `max_seconds` | number; the whole answer must be in by then |
| `method` | `GET`, `HEAD`, `OPTIONS` or `POST` |
| `headers` | object of header names and values to send |
| `body` | text a `POST` sends |
| `login` | the name of a login on the connector's host |
| `expect_headers`, `json_rules` | lists of rules, see [HTTP rules](../README.md#http-rules) |
| `expect_json` | JSON whose values must be in the answer |

A connector must report a check as failed if it finds a key there that it does not know.

The request also carries `X-Thump-Probes`, what this connector can do, comma-separated: the schemes it supports, `http-rules` if it follows `http`, `http-post` if its host allows `POST`, and `http-logins` if its host has logins. It is not covered by the signature. Cloud uses it to refuse a check that the connector could not run; without the header it assumes `http,https`. A connector that still receives a scheme it does not know must report that check as failed.

`X-Thump-Version` names the build that is running, such as `0.2.0+e79731f87696`: the version, then the first 12 digits of the commit if it is known. It is not signed either, and Cloud only displays it.

That is everything Cloud can ever tell a connector. A new config replaces the running schedule without restarting the process.

### Observations

`POST /v1/connector/observations` (signed, write). At most 256 KiB and 1,000 items.

```json
{"observations": [{"check_id": "chk_…", "ok": false, "at": "2026-12-12T09:00:05+00:00", "detail": "HTTP 503, expected 200"}]}
```

- `200 {"seq": N, "accepted": a, "dropped": d}`. Items for checks not assigned to this connector, unknown ids, malformed items, and items stamped more than 300 s in the future are dropped. Dropped items are not retried.
- `400` the batch itself is malformed. The sequence is spent; do not resend.
- `detail` says in plain words why a probe failed, for people to read: `HTTP 503, expected 200`, `Connection refused`, `Timed out: no response within 5s`, `DNS lookup failed: …`, `TLS certificate rejected: …`. A successful `dns` probe names the addresses found, and a `postgres` failure quotes the server's error message. A failed HTTP rule is named, without the value that was found. Nothing else a service answers is sent. It is optional, has no fixed set of values, and is truncated to 512 characters.
- Send in the order observed. Cloud applies state only from an observation at least as new as the last one applied (same rule as thump's SQLite and Redis stores), so late delivery never flips a check backwards; it is still recorded as an event.

### Buffering

The client keeps a bounded in-memory buffer (default 10,000). When full, it drops the oldest observation that is not in flight and counts it. Batches of up to 500 are flushed every 5 s or on new data, with exponential backoff to 60 s while Cloud is unreachable. Disk spill is a later option.

### Not in v1

Key rotation (`POST /v1/connector/rotate`, signed by the old key, registering a new public key) and a connector heartbeat with version reporting. Mutual TLS is not used: request signatures give the same identity guarantee and survive TLS-terminating proxies on customer networks.
