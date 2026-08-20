# Consolidated Security Audit

Date: 2026-08-20  
Scope: public REST/SSE API, collectors, continuous scheduler, PostgreSQL access,
container runtime, logging, dependencies and externally supplied content through
Block 10.

This combines a source-level review of the complete MVP attack surface with
dependency advisory scanning, static security analysis and bounded local load
testing. It is not a penetration test or a production capacity certification.

## Threat model

The service has a public, read-only HTTP API and continuously ingests hostile or
malformed data from public internet sources. Source configuration and environment
variables are trusted operator inputs. The database and container network are not
trusted destinations for collector-supplied URLs.

Primary risks are SSRF, oversized or pathological payloads, credential disclosure,
SQL injection, resource exhaustion, duplicate/racing workers, poisoned ranking data
and an external source preventing the rest of the pipeline from progressing.

## Findings resolved in Block 8

| Severity | Finding | Resolution |
| --- | --- | --- |
| High | Two API replicas could poll the same source simultaneously. | Due sources are claimed in a short transaction using `FOR UPDATE SKIP LOCKED`; `last_polled_at` advances before network I/O. |
| High | One unexpected source-level orchestration exception could abort `gather` and lose the rest of the cycle. | Every source run now has an outer isolation boundary and reports only its failure type. |
| Medium | Sleeping on `Retry-After` inside a collector could hit its deadline and let a later cycle retry before the quota window ended. | A rate-limited run now exits immediately and transactionally moves that source's next eligibility; hostile hints remain capped at 300 seconds. |
| Medium | Parser exceptions and the HTTP client's INFO access line could copy hostile content or configured URL queries into logs. | Crash and persistence logs retain only source/stage/type; HTTP client access logs are suppressed and retry logs use source identity instead of target URLs. |
| Medium | A backlog could monopolize the API process indefinitely. | Source concurrency, claims, collector deadlines, stage batch sizes and batches per cycle are all independently bounded. |
| Low | A startup failure after allocating the database or HTTP client could skip cleanup. | Long-lived resource construction and shutdown now share one `try/finally` owner. |

## Findings resolved in Block 10

| Severity | Finding | Resolution |
| --- | --- | --- |
| Medium | `pip-audit` reported CVE-2025-71176 in the development-only pytest 8.4.2 installation. Predictable temporary directories could be attacked by another local user. | The development constraint now requires pytest 9.0.3 or newer; the validated environment uses 9.1.1 and a second advisory scan reports no known vulnerabilities. |
| Low | An empty DNS answer reached an `assert`, producing an implementation error instead of a retryable network failure. Assertions also disappear under `python -O`. | Empty validated target sets now raise `TransientHttpError`, with a regression test. Other production assertions found by Bandit were replaced by explicit invariant checks. |

## Effective controls

### Outbound network

- Only `http` and `https` are accepted.
- DNS answers are checked for non-public addresses and the validated address is
  pinned for the connection, including every redirect hop.
- Credentials are stripped on cross-origin redirects.
- Response bytes, redirects, connect/read timeouts, total fetch time, retries,
  per-source deadlines and request concurrency are bounded.
- Feed parsing receives already-downloaded bytes and never opens its own transport.

### External content and storage

- Collector-specific item counts and configuration values have hard ceilings.
- Text, URLs, identifiers and token arrays are capped before persistence and also
  constrained by the schema.
- Stored links allow only HTTP(S); markup is stripped before public titles are built.
- Raw ingestion is idempotent, normalization and clustering are serialized by
  transaction advisory locks, and conflicts are enforced by database constraints.
- SQL is built with SQLAlchemy expressions or fixed SQL fragments; external values
  remain bound parameters.

### Public API and streaming

- The API is intentionally read-only and public; there are no mutation or admin
  endpoints in this release.
- Query strings, slugs, cursors, timestamps and page sizes are validated and capped.
- Search wildcard characters are escaped and result pagination is keyset-based.
- SSE subscribers and per-subscriber queues are bounded; slow clients lose old live
  events instead of growing process memory.
- Production debug mode is rejected, health responses omit version details in
  production, and readiness errors log only exception types.

### Secrets and runtime

- Secrets come from environment configuration, use `SecretStr`, and are absent from
  source rows and public schemas. `.env` files are ignored by Git.
- PostgreSQL is loopback-bound on the host; the API uses a non-superuser role.
- The API container runs as a non-root user with a read-only application install,
  dropped Linux capabilities and `no-new-privileges`.
- SSE events are emitted only after the database transaction that created their
  state has committed.

### Dependency and source scanning

- `pip check` reports a consistent environment.
- `pip-audit` reports no known vulnerabilities after the pytest update. The local
  package itself is not published on PyPI and is therefore correctly skipped.
- Bandit reports no low, medium or high findings in `app/` and `migrations/` after
  triage. Non-cryptographic randomness remains limited to retry jitter.

## Residual risks and deployment requirements

- There is no in-process per-IP request limiter. Internet deployment must put the
  API behind a reverse proxy or platform with TLS, connection limits and request
  rate limits. Do not trust arbitrary forwarded headers.
- `/metrics` exposes only bounded counters, source slugs and exception type names,
  but it is intentionally unauthenticated in this read-only MVP. Restrict that path
  at the reverse proxy when operational state should not be public.
- SSE is process-local and has no replay log. With multiple replicas, sticky routing
  or an external event layer would be needed for complete delivery; this is an
  availability limitation, not an authorization boundary.
- Collected author handles and raw public content are retained indefinitely. A real
  production policy must define retention, deletion and backup access.
- Returned HTTP(S) links lead to third-party sites. API consumers must render text
  escaped and should apply their own navigation/trust policy.
- Source configuration is changed directly in the database. Database write access is
  therefore administrative access and must be restricted and audited.
- The Python dependency ranges and `python:3.12-slim` base tag are not a byte-for-byte
  lock. Production CI should generate a reviewed lock, rebuild regularly and scan
  the resulting OS image. Docker Scout was not available in this environment, so no
  base-image CVE claim is made here.
- The bounded local load run sent 240 requests at concurrency 12 with no failures.
  That checks stability on this machine, not resistance to internet-scale denial of
  service; reverse-proxy limits remain mandatory.

## Verification coverage

Automated tests cover SSRF/address policy, redirect credential stripping, body and
time limits, hostile text bounds, deduplication races, scheduler source leases,
source failure isolation, rate-limit delay policy, committed event publication,
SSE queue limits, production debug rejection, non-superuser database access and
graceful cancellation of a stuck cycle. The complete suite, migration drift check,
Ruff and MyPy are rerun before the Block 10 commit. Measured query and load results
are recorded in `docs/performance-audit.md`.
