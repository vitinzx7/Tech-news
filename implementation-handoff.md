# Tech Signals API: Implementation Handoff

Date: 2026-08-20

Application version: 0.1.0

Branch at handoff: `main`
Last implementation commit before documentation: `2dd6ef5`

## Final state

The MVP is implemented and operational. Docker Compose starts PostgreSQL, applies
Alembic migrations in a one-shot job, and starts a healthy FastAPI process with the
continuous scheduler enabled by default.

The product exposes a read-only signals API and an interactive Swagger interface. It
does not include a custom frontend. Local entry points are:

- API: `http://127.0.0.1:8000`
- Swagger UI: `http://127.0.0.1:8000/docs`
- OpenAPI: `http://127.0.0.1:8000/openapi.json`
- SSE: `http://127.0.0.1:8000/v1/stream`

The last full implementation validation completed with 427 tests, Ruff clean, MyPy
clean across 95 source files, Alembic without model/schema drift, valid Compose
configuration, a healthy runtime container, no known Python dependency advisories
and no Bandit findings in application/migration code.

## Final architecture

The system is a modular monolith with one durable dependency: PostgreSQL.

```text
sources table
    |
    v
scheduler -> source lease -> collector -> RawItem transaction
                                      |
                                      v
                        normalization + exact dedup
                                      |
                                      v
                           NormalizedItem transaction
                                      |
                                      v
                           clustering + topic links
                                      |
                                      v
                              Story transaction
                                      |
                                      v
                         trend scores + snapshots
                                      |
                                      v
                          REST reads + committed SSE
```

FastAPI owns application lifecycle, scheduler, shared HTTP client, database pool,
event broker and process-local metrics. PostgreSQL owns durable state, uniqueness,
source leases and stage-level advisory locks. There is no background worker service,
message broker, cache, vector database or LLM dependency.

## Principal files

### Runtime and configuration

| File | Responsibility |
| --- | --- |
| `app/main.py` | Creates the app and owns startup/shutdown resources |
| `app/core/config.py` | Validated immutable settings, secret handling and database URL |
| `app/database/session.py` | Async engine, bounded pool and caller-owned transaction sessions |
| `docker-compose.yml` | PostgreSQL, migration job, API limits and container hardening |
| `Dockerfile` | Two-stage non-root application image |
| `docker/entrypoint.sh` | Separate `api` and `migrate` commands |

### Collection and network safety

| File | Responsibility |
| --- | --- |
| `app/collectors/base.py` | Collector contract, deadline and result isolation |
| `app/collectors/registry.py` | Collector name to implementation mapping |
| `app/collectors/hackernews.py` | Hacker News listings and item mapping |
| `app/collectors/github.py` | Repository release mapping and partial failure handling |
| `app/collectors/rss.py` | RSS/Atom parsing from already-fetched bytes |
| `app/collectors/bluesky.py` | Public feed/post mapping |
| `app/core/http.py` | Bounded HTTP, redirects, address pinning and credential policy |
| `app/core/netguard.py` | Public IP/DNS policy used for SSRF prevention |

### Domain and algorithms

| File | Responsibility |
| --- | --- |
| `app/domain/models/item.py` | Raw and normalized item schema and indexes |
| `app/domain/models/story.py` | Story counters, scores, status and ranking indexes |
| `app/domain/models/topic.py` | Topic catalogue and Story association |
| `app/domain/models/trend.py` | Immutable trend snapshot schema |
| `app/services/normalization.py` | Canonical item derivation |
| `app/services/tokenization.py` | Fingerprints, bounded tokens, aliases and version handling |
| `app/services/deduplication.py` | Exact lookup index and lexical candidate similarity |
| `app/services/ingestion.py` | Raw storage and normalization queue orchestration |
| `app/services/clustering.py` | Incremental Story assignment and counter maintenance |
| `app/services/topics.py` | Rule-based multi-topic classifier |
| `app/services/trends.py` | Trend/rising scores, status transitions and snapshots |

### Pipeline and public boundary

| File | Responsibility |
| --- | --- |
| `app/services/pipeline.py` | End-to-end bounded cycle and stage/source isolation |
| `app/services/scheduler.py` | Repeated cycles and graceful bounded shutdown |
| `app/core/events.py` | Bounded process-local event fan-out |
| `app/services/metrics.py` | Bounded process-local operational registry |
| `app/repositories/stories.py` | Bounded public reads and batch enrichment |
| `app/api/routes/signals.py` | REST rankings, catalogue, search and SSE routes |
| `app/api/routes/metrics.py` | Operational metrics route |
| `app/schemas/public.py` | Stable API response contract, separate from ORM models |

## Database and migrations

The migration chain is:

1. `24b6874b9b7d_create_core_signal_domain.py`: baseline tables, constraints and
   indexes;
2. `0002_seed_default_sources.py`: 14 default source rows;
3. `0003_one_url_per_source.py`: partial unique source/URL-digest guarantee;
4. `0004_seed_topics.py`: nine initial topics;
5. `0005_story_engagement_bigint.py`: aggregate engagement capacity;
6. `0006_optimize_candidate_lookup.py`: `btree_gin` and composite token/time index.

Important invariants:

- `(source_id, external_id)` makes raw polling idempotent.
- `raw_item_id` is unique in normalized items.
- `(source_id, url_hash)` is unique when a URL digest exists.
- text/URL/token lengths and non-negative metrics are checked in Python and SQL.
- one trend snapshot exists per Story/time bucket.
- foreign-key actions preserve intended lifecycle (`CASCADE` or `SET NULL`).

The application role owns its database/schema for migrations but is not a cluster
superuser. The superuser secret is supplied only to the PostgreSQL bootstrap
container, not the API.

## Algorithm decisions

### Raw versus normalized data

Raw rows preserve source output and make normalization replayable without network
access. Normalized rows contain only the canonical fields needed by deduplication,
clustering, trends and public evidence.

### Deduplication versus clustering

Deduplication removes repeated publications inside one source. It must never remove
the same event reported by different sources. Clustering consumes those independent
reports and turns them into one Story; source diversity then becomes ranking
evidence.

### Similarity

The scorer is symmetric and lexical. It combines weighted token Dice overlap,
character phrasing and time, with explicit version agreement/conflict handling. URL
identity is certainty. Candidate selection is index-backed, relevance-first and
bounded before full scoring.

Known semantic near-misses remain accepted. Do not add embeddings or an LLM without
a labeled evaluation showing that the accuracy gain justifies cost, privacy and
operational complexity.

### Clustering

Clustering processes items sequentially under an advisory lock because each item
must see earlier assignments from the same batch. Cross-source and same-source
similarity thresholds differ. This policy is important for recurring publisher
series and should not be flattened into one threshold.

### Topics

The current classifier is an explainable bounded keyword/phrase rule table. It can
assign multiple topics and weights headline evidence more strongly than body text.

### Trends

Scores are derived from recency, item/source growth, source-kind diversity,
credibility and normalized engagement. Snapshots provide prior state for velocity.
Status is calculated from metrics, not assigned by content generation.

Exact formulas and current thresholds are documented in `docs/architecture.md` and
implemented in `app/services/trends.py`.

## Collector catalogue

The four implementations are Hacker News, GitHub releases, RSS/Atom and Bluesky.
The seed catalogue includes Hacker News, GitHub releases, LWN, Ars Technica,
Phoronix, Rust, Go, Python, Kubernetes, Cloudflare, AWS, GitHub and OpenAI blogs, and
two Bluesky technology feeds.

Collector configuration lives in `sources.config`, while cadence and credibility
live in normal columns. Operator edits are preserved because the seed migration uses
`ON CONFLICT (slug) DO NOTHING`.

The optional `GITHUB_TOKEN` raises public API quota only. Keep it in `.env`/platform
secrets and never in source rows, commits, logs or documentation.

## Security posture

Implemented controls include:

- shared SSRF-aware HTTP transport with address pinning and redirect revalidation;
- cross-origin credential stripping;
- response size, time, redirect, retry and concurrency bounds;
- hostile text and array limits before database drivers/indexes;
- conflict-safe writes and database-backed concurrency controls;
- public Pydantic schemas that exclude raw metadata;
- escaped search wildcards and validated cursors/limits;
- redacted secrets and error-type-only operational logs;
- non-superuser PostgreSQL access and non-root API container;
- loopback host publishing, dropped capabilities and `no-new-privileges`;
- bounded SSE subscribers/queues and metrics cardinality.

The complete threat model and residual deployment requirements are in
`docs/security-audit.md`.

## Verification

The suite exercises pure algorithms and real PostgreSQL behavior. Database tests run
the Alembic chain instead of replacing it with `metadata.create_all`.

Primary verification commands:

```bash
docker compose up -d postgres
REQUIRE_DB=1 .venv/bin/pytest
.venv/bin/ruff check app tests migrations
.venv/bin/mypy app tests migrations
.venv/bin/alembic check
docker compose config --quiet
```

Coverage includes collectors, SSRF, redirects, deadlines, hostile payloads, domain
constraints, same-source deduplication, normalization races, clustering correctness,
topic classification, trend transitions, keyset pagination, public schemas, SSE
capacity, source leasing, failure isolation, shutdown, metrics and runtime lifecycle.

The performance audit measured SQL plans, the removed exact-lookup N+1, lexical CPU
cost, public query counts and a bounded concurrent HTTP run. See
`docs/performance-audit.md` for numbers and their interpretation limits.

## Accepted limitations and remaining debt

1. There is no custom frontend. Swagger is the only browser interface.
2. The API is intentionally public/read-only and has no user authentication or admin
   mutation surface.
3. Source administration requires restricted database access.
4. SSE and metrics are process-local with no replay/cross-replica aggregation.
5. Lexical similarity and rule topics have documented semantic false positives and
   false negatives.
6. Substring search uses `%ILIKE%`; `pg_trgm` is deferred until measured growth.
7. Clustering has sequential per-item SQL, bounded by batch/cycle ceilings.
8. No retention/deletion policy exists for raw content and author handles.
9. Backups, restore drills, TLS, inbound rate limits and reverse-proxy policy are not
   supplied by this local Compose stack.
10. Python ranges and the base image tag are not a reproducible lock. CI should add
    reviewed dependency locking and OS image scanning.
11. Live-provider success depends on remote availability and quota. Hermetic tests do
    not prove future third-party uptime.

## Recommended next steps

### Before first internet deployment

1. Choose a host/reverse proxy with TLS, request/connection limits and trusted proxy
   headers.
2. Create production secrets in the platform secret store; keep `DEBUG=false` and
   do not expose PostgreSQL publicly.
3. Add backup, restore and retention policies, including raw public content.
4. Add CI with PostgreSQL, full tests, migration drift, dependency advisory scanning
   and container image scanning.
5. Run a staging collection period and review Story merges, score distribution,
   collector errors and database growth.

### After measured product use

1. Build a separate frontend consumer if a curated browser experience is needed.
2. Expand the labeled similarity corpus from manually reviewed production pairs.
3. Evaluate `pg_trgm` when search plans/latency show a real need.
4. Optimize sequential clustering only if queue age or stage metrics breach an
   explicit target.
5. Introduce a durable event layer only if multiple API replicas and replay are
   required.
6. Consider semantic models only behind an optional classifier/scorer interface and
   only after offline accuracy/cost evaluation.

## Commit history by block

| Block | Commit | Message |
| --- | --- | --- |
| 1 | `21d212e` | `chore: initialize tech signals api` |
| 2 | `9d478e2` | `feat: implement core signal domain` |
| 3 | `8e7cae4` | `feat: add initial technology collectors` |
| 4 | `b84ebca` | `feat: add signal normalization and deduplication` |
| 5 | `32dc643` | `feat: add story clustering and topic classification` |
| 6 | `07f8a27` | `feat: add metric based trend engine` |
| 7 | `f31077e` | `feat: expose public signals api and sse` |
| 8 | `01a8111` | `feat: add continuous signal pipeline` |
| 9 | `4f3785b` | `feat: add pipeline observability` |
| 10 | `2dd6ef5` | `perf: optimize signal candidate lookup` |
| 11 | this handoff commit | `docs: complete project documentation` |

## Handoff checklist

- Read `README.md` for startup and API use.
- Read `docs/architecture.md` before changing stage boundaries or algorithms.
- Read `docs/security-audit.md` before changing HTTP, logging, secrets or deployment.
- Read `docs/performance-audit.md` before adding indexes or infrastructure.
- Run the full PostgreSQL-backed suite before and after changes.
- Keep changes scoped and preserve one commit per coherent block of work.
- Never commit `.env` or use production data/secrets in tests or AI prompts.
