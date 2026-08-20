# Architecture and Algorithms

## System shape

Tech Signals is a modular monolith: one FastAPI process owns the HTTP API,
scheduler, collectors and in-process SSE broker; PostgreSQL owns durable state and
cross-process coordination. Alembic is run by a separate one-shot container before
the API starts.

This shape keeps the MVP operable without Redis, Celery, Kafka or a language model.
The module boundaries still allow a stage to move out of process later if measured
load justifies the operational cost.

## Module map

| Area | Main files | Responsibility |
| --- | --- | --- |
| Application lifecycle | `app/main.py` | Settings, database, HTTP client, scheduler and event broker ownership |
| Configuration | `app/core/config.py` | Validated immutable environment settings and safe DSN construction |
| Outbound network | `app/core/http.py`, `app/core/netguard.py`, `app/core/retry.py` | SSRF policy, address pinning, redirects, limits and retry policy |
| Collectors | `app/collectors/` | Convert source-specific payloads into detached `RawItem` objects |
| Persistence | `app/domain/models/`, `app/repositories/` | ORM schema and bounded queries |
| Normalization | `app/services/normalization.py`, `app/services/ingestion.py` | Raw queue processing, canonical fields and exact same-source deduplication |
| Similarity | `app/services/tokenization.py`, `app/services/deduplication.py` | Fingerprints, weighted tokens and bounded lexical similarity |
| Stories and topics | `app/services/clustering.py`, `app/services/topics.py` | Incremental grouping and deterministic multi-topic classification |
| Trend engine | `app/services/trends.py` | Metric-based scores, status transitions and snapshots |
| Continuous pipeline | `app/services/pipeline.py`, `app/services/scheduler.py` | Source leases, stage isolation, cadence and graceful shutdown |
| Public interface | `app/api/routes/`, `app/schemas/` | REST/SSE endpoints and stable public response models |
| Observability | `app/core/logging.py`, `app/services/metrics.py` | Structured logs and bounded process-local metrics |

## Durable model

| Table | Role |
| --- | --- |
| `sources` | Collector selection, JSON configuration, weight, interval and lease timestamp |
| `raw_items` | Append-only source representation and normalization work queue |
| `normalized_items` | Clean canonical fields, tokens, URL digest, metrics and optional Story link |
| `stories` | One detected event with maintained counters, representative title and current scores |
| `topics` | Seeded technology topic catalogue |
| `story_topics` | Many-to-many Story classification with confidence |
| `trend_snapshots` | Immutable score samples used for velocity and status history |

`RawItem` and `NormalizedItem` are separate on purpose. Raw data can be replayed
through improved normalization rules without another network request, while public
queries use only the bounded derived representation.

## End-to-end flow

1. The scheduler wakes on a bounded tick.
2. A short transaction claims due source rows with `FOR UPDATE SKIP LOCKED` and
   advances `last_polled_at` before network I/O.
3. Collectors run concurrently up to the configured semaphore. One source failure is
   converted to a source report and does not cancel other collectors.
4. Each successful source result is stored in its own transaction with
   `ON CONFLICT DO NOTHING` idempotency.
5. Normalization, clustering and trends run in separate bounded transactions. A
   failed derived stage does not erase collected raw data.
6. Story and trend SSE events are published only after the corresponding transaction
   commits.
7. The scheduler records timings and counters, waits for the remainder of its tick,
   and supports bounded cancellation during shutdown.

Per-source polling intervals remain in the database. The scheduler tick only decides
how often to look for due rows.

## Collectors and network boundary

The collector registry maps the `sources.collector` value to Hacker News, GitHub,
RSS/Atom or Bluesky implementations. Collector output is detached from a database
session; persistence remains the pipeline's responsibility.

The shared `SafeHttpClient` is the only transport collectors may use. It provides:

- `http`/`https` scheme allow-listing;
- public-address DNS validation and connection address pinning;
- revalidation after each redirect;
- credential stripping when origin changes;
- no ambient proxy trust;
- compressed-response refusal to avoid decompression bombs;
- bounded redirects, bytes, connections, retries and wall-clock duration;
- rate-limit hints returned to the scheduler instead of sleeping a worker.

RSS parsers receive downloaded bytes and cannot fetch arbitrary URLs themselves.

## Normalization and exact deduplication

Normalization strips control characters and markup, validates/truncates external
text, canonicalizes HTTP(S) URLs, removes known tracking parameters, hashes canonical
URLs, derives registrable domains and creates bounded headline fingerprints/tokens.
Missing publication times fall back to collection time.

Exact deduplication answers a narrow question: did the same source publish this item
again under another upstream identifier? It uses source ID plus canonical URL digest
or exact headline fingerprint inside a time window. Different sources are never
collapsed here because independent corroboration is the product signal.

One query fetches exact candidates for the whole normalization batch. An in-memory
index reapplies source identity and each signature's time window, and also catches
duplicates within the current not-yet-inserted batch. Database constraints remain the
last concurrency boundary.

## Candidate similarity

Plausible neighbors are selected through indexed exact URL, exact fingerprint or
token-overlap predicates inside a time window. `btree_gin` lets the composite
`(title_tokens, published_at)` GIN index apply token and time conditions together.

Before the candidate cap is applied, SQL orders by:

1. exact canonical URL;
2. exact headline fingerprint;
3. number of shared significant tokens;
4. temporal distance and deterministic tie-breakers.

The final symmetric lexical score combines weighted Dice token overlap, bounded
character-level phrasing similarity and recency. Matching versions add evidence;
conflicting versions apply a strong penalty. All token counts, alias work and
candidate sets are bounded.

## Story clustering

Clustering is incremental and transactionally single-writer through an advisory
lock. It processes the oldest unassigned normalized rows first. Each item either:

- joins the highest-scoring recent Story candidate; or
- creates a new Story.

Cross-source corroboration uses a lower similarity threshold than repeated items
from one source. This prevents a publisher's recurring house style from creating
false evidence while still allowing independently worded reports to converge.

The representative title is selected by a deterministic total ordering over token
signal, title length and fingerprint. Story counters and engagement are maintained on
write. The service flushes each assignment so the next item in the batch sees it;
this is why clustering is sequential and bounded rather than bulk-parallel.

## Topic classification

Topics are a seeded catalogue covering artificial intelligence, cybersecurity,
programming, cloud, Linux, hardware, open source, science and startups. A bounded
rule table checks title and content keywords/phrases, gives title evidence more
weight and can assign multiple topics. The output includes confidence and internal
matching evidence; only confidence and public topic data leave the API.

No language model is required. Rules are explainable, deterministic and cheap to
test. Semantic classification remains a possible future enhancement behind this
stage, not a current dependency.

## Trend engine

The engine scores active Stories once per time bucket and stores immutable snapshots.
It loads source evidence and previous snapshots in batch, so work is constant-query
rather than one read per Story.

The current trend score is:

```text
100 * (
  0.25 * recency
  + 0.22 * source-kind diversity
  + 0.14 * source count
  + 0.17 * item velocity
  + 0.12 * engagement
  + 0.10 * average source credibility
)
```

The rising score emphasizes change:

```text
100 * (
  0.46 * item velocity
  + 0.22 * source growth
  + 0.17 * recency
  + 0.15 * positive trend-score delta
)
```

Logarithmic and exponential normalization prevent one large engagement count from
dominating the range. Status transitions are metric based: `new`, `rising`,
`trending`, `stable` or `cooling`.

## REST API and pagination

Public Pydantic schemas prevent internal ORM fields and raw metadata from leaking.
Ranking and recent endpoints use opaque keyset cursors over `(score, id)` or
`(last_activity_at, id)`. Page enrichment loads topics and source-kind counts with
two batch queries, not one query per Story.

Input lengths, slugs, timestamps, limits and cursors are validated. Search escapes
wildcard characters before case-insensitive matching. See the endpoint table in the
root README or the generated OpenAPI interface at `/docs`.

## SSE

The event broker fans committed Story and trend transitions into one bounded queue
per subscriber. A slow client loses its oldest queued event instead of growing
memory. Subscriber capacity is checked before allocating a queue, and heartbeat
comments keep idle connections alive.

The broker is deliberately process-local. There is no replay log, delivery guarantee
or cross-replica fan-out in the MVP.

## Observability

JSON logs include source, collector, counts, error type and durations without copying
remote payloads, configured URL queries or exception messages. HTTP library request
logs are suppressed to avoid URL token leakage.

`GET /metrics` exposes process start time, cycle health, aggregate pipeline counters,
per-stage timings and bounded per-source collector metrics. It is process-local and
resets on restart.

## Concurrency and failure isolation

- Source leasing: row locks with `SKIP LOCKED` across API replicas.
- Normalization, clustering and trends: separate transaction advisory locks.
- Network work: bounded per-cycle source and per-collector request semaphores.
- Persistence: unique constraints and conflict-safe inserts.
- Stage boundaries: independent transactions and exception isolation.
- Shutdown: scheduler stop signal followed by bounded cancellation if a cycle hangs.

## Security and operational boundaries

The API container uses a non-root user, dropped capabilities and
`no-new-privileges`. PostgreSQL is host-loopback-bound and the application connects
with a non-superuser role. Production debug mode is rejected.

The service is still an internet-facing read API and collector. TLS, inbound request
limits, trusted forwarded headers, metrics access policy, backups and retention are
deployment responsibilities. Detailed findings and verification are in
`docs/security-audit.md`.

## Accepted limitations

- Lexical similarity cannot reliably separate every semantic near-miss.
- Rule-based topics trade semantic recall for explainability.
- `%ILIKE%` search currently scans the bounded corpus; measured cost is documented in
  `docs/performance-audit.md`.
- Clustering uses sequential per-item SQL to preserve incremental semantics.
- SSE and metrics do not aggregate across workers.
- Source administration occurs in the database, not through a public endpoint.
- No data retention policy is implemented. The small same-origin web interface is
  read-only and deliberately reuses the public REST and SSE contracts.
