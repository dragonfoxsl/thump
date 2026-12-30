# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project aims
to follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.3.1] - 2026-12-31

### Fixed

- Heartbeats with a `schedule` in the hour that repeats when clocks go back. A
  missed run could be noticed up to an hour late, and for one second in that hour
  a healthy check could show as down. Time zones without clock changes were never
  affected.
- The README's Kubernetes commands for creating the secret were garbled and did not run.

## [0.3.0] - 2026-12-29

### Added

- **HTTP rules.** An HTTP probe can expect several status codes or ranges
  (`200, 204, 300-399`), an answer within `max_response_time`, response headers,
  and JSON: paste the values you expect (`expect_json`) or write rules such as
  `queue.depth < 100` (`json_rules`). It can send `HEAD`, `OPTIONS` or `POST`,
  headers and a body. See "HTTP rules" in the README. Existing checks behave as
  before.
- The connector follows the same rules from Cloud and announces that it does.
  `POST` needs `--allow-post` on the connector's host.
- **Logins for HTTP checks** on a connector: `--logins` names a file with headers
  such as a bearer token, and the URLs they may go to. Cloud only knows the
  login's name. See `docs/connector.md`.

## [0.2.1] - 2026-12-29

### Fixed

- The connector stops at once when told to, for example by `docker stop`, and
  first sends the results it still holds. In a container it ignored the signal
  until Docker killed it after 10 seconds.
- `docs/connector.md` names a release in its commands, says to remove the old
  container when updating, and passes the token as `--token=`, because a token
  can start with a dash.

## [0.2.0] - 2026-12-29

### Added

- **`thump connector`** (`python -m thump.connector`): runs thump's scheduler
  inside a private network and sends signed probe results to Thump Cloud over
  outbound HTTPS. Ed25519 keys generated on the host, replay protection,
  bounded buffering through outages, and a local `--allow` host/CIDR
  allowlist. See `docs/connector.md`. Adds `cryptography` as a dependency.
- **Readable probe failures.** A failed probe's event detail now names the
  cause: connection refused, timeout, DNS, TLS, or `HTTP 500, expected 200`.
  The server and the connector log a line when a probe starts failing, fails
  for a different reason, or recovers.
- **More probe types**, chosen by the URL: `tcp://`, `dns://`, `tls://`
  (certificate expiry), `postgres://` and `redis://`. None of them logs in, so
  no credentials are needed. They work in self-hosted thump and in the
  connector, and `--allow` covers all of them.
- The connector tells Cloud which build it runs, commit included, each time it
  fetches its checks. Cloud can then show which connectors are due for an update.

### Changed

- The connector waits out a wrong clock and an unreachable Cloud, keeping its key
  and its results. `up` replaces its key only once a new one is registered.
- Without `--allow`, the connector no longer probes link-local and cloud
  metadata addresses.
- The connector's `--cloud` must be `https://`, except on the same machine or
  with `--insecure-http`.
- A check that a connector may not or cannot run (outside `--allow`, malformed,
  or of an unknown type) is now reported as failed with the reason. It used to
  be skipped, so Cloud kept waiting for a result.

- The `latest` image is now the newest release. It used to be the newest commit on
  `main`, which has its own tag, `main`.

### Fixed

- A malformed URL from Cloud no longer stops a connector that uses `--allow`.
- A probe whose URL cannot be parsed now counts as a failure instead of only
  logging an exception on every tick.

## [0.1.0] - 2026-07-23

### Added

- **Single-prober lease.** With `driver: redis`, replicas share a probe lease,
  so a private endpoint is polled once per interval regardless of replica count
  instead of once per pod. SQLite grants unconditionally (single-replica).
- **Startup jitter** staggers the first probe across replicas and co-booting
  checks; probe scheduling is now fixed-rate rather than fixed-delay.
- **`/readyz`** readiness endpoint (store reachable). `/healthz` is now pure
  process liveness and stays `200` even when the store is down.
- **Metrics:** `thump_check_consecutive_failures` and
  `thump_build_info{version=...}`.
- **`THUMP_LOG_FORMAT=json`** for one-line structured logs.
- **Deployment references:** `docker-compose.yml` (thump + persistent Redis),
  `deploy/kubernetes.yaml`, and a Dockerfile `HEALTHCHECK`.
- **`SECURITY.md`** documenting the security model and reporting process.
- Quality gates: `ruff`, `mypy --strict`, and a coverage floor, all enforced
  in CI.
- **`THUMP_LEASE_TTL`** and **`THUMP_HOLDER`** env vars: tune probe-lease
  failover speed, and name the probing replica (`redis-cli get
  thump:probe-leader`).
- **Real-Redis integration tests** (run in CI against a Redis service, and
  locally via `REDIS_URL`) covering lease expiry, renewal, and takeover — the
  distributed semantics fakeredis can't prove.
- **`scripts/e2e-redis.sh`:** a container end-to-end (two replicas + Redis +
  probe target) exercising heartbeats, probes, the lease, and leader failover.
- **Supply chain:** published images are cosign-signed and carry an SBOM and
  build provenance.
- **Observability extras:** `deploy/grafana-dashboard.json` and
  `deploy/prometheus-alerts.yml`.
- **Dependabot** for Python (uv), GitHub Actions, and Docker base images.

### Changed

- The probe HTTP client no longer follows redirects (a `302` to a login page
  must not read as "up"), and has a bounded connection pool and default
  timeout.
- Ping request bodies are read with a bounded buffer, so a large or endless
  body cannot exhaust memory (behaviour unchanged: still truncated, not
  rejected).

### Security

- Point Kubernetes `livenessProbe` at `/healthz` and `readinessProbe` at
  `/readyz`: a Redis blip no longer restarts a healthy pod.
