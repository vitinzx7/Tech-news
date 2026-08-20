# Performance Audit

Date: 2026-08-20

This audit used the local Docker Compose PostgreSQL 17 database and the real corpus
collected by the application. Initial index measurements used 632 normalized items;
the continuously running collectors grew the corpus to 801 normalized items and 730
stories before the public-query measurements. Results describe this machine and this
dataset only.

## Known debt: before and after

| Path | Before | After | Result |
| --- | --- | --- | --- |
| Token plus time candidate filter (`ai`, 36 rows) | Two bitmap index scans joined with `BitmapAnd`; 0.818 ms | One `Bitmap Index Scan` on `ix_normalized_items_tokens_published_gin`; 0.702 ms | Both predicates are now served by one GIN index using `btree_gin`. |
| Exact duplicate lookup for 40 normalized items | 44 SQL commands, including 40 duplicate reads | 5 SQL commands, including 1 duplicate read | Existing signatures are fetched once and indexed in memory with the per-item time window preserved. |
| Bounded candidate ranking, 50 real probes | Recency-first p50 17.79 ms, p95 68.12 ms | Relevance-first p50 20.65 ms, p95 59.45 ms | Exact signals and token overlap now decide which rows survive the limit. Full similarity still determines final order. |

The timings are small-sample observations, not universal speedup claims. The query
count reduction and the changed SQL plan are the durable results.

## Query plans

With 730 stories, `EXPLAIN (ANALYZE, BUFFERS)` reported:

| Query | Execution time | Plan shape |
| --- | ---: | --- |
| Trend ranking, 101 rows | 0.306 ms | Backward index-only scan plus bounded incremental sort on the UUID tie-breaker |
| Rising ranking, 101 rows | 0.130 ms | Backward index-only scan plus bounded incremental sort |
| Recent stories, 101 rows | 0.252 ms | Backward activity index scan plus bounded incremental sort |
| Search for `python`, 49 matches | 2.652 ms | Activity index scan plus sequential member-title scan over 801 items |

The `%term%` search cannot use a regular btree index. Its current cost does not
justify adding `pg_trgm`; revisit that decision when corpus growth makes the measured
plan slow, not merely because a sequential scan exists.

`StoryRepository.list_stories(limit=100)` executes three SQL statements regardless
of page size: the bounded story page, topics for those story IDs, and source-kind
counts for those IDs. No per-story read was observed.

## CPU profile

Scoring 20,000 pairs from 250 real items took 3.292 seconds, about 6,076 pairs per
second. `difflib.SequenceMatcher` was the largest cumulative cost, followed by token
overlap and bounded alias lookup. Candidate queries cap the number of pairs reaching
the scorer, so replacing the lexical algorithm is not justified by this profile.

## Bounded load run

One Uvicorn process received 60 requests for each path at total concurrency 12:

| Path | p50 | p95 | Maximum |
| --- | ---: | ---: | ---: |
| `/v1/stories?limit=100` | 237.67 ms | 637.38 ms | 667.34 ms |
| `/v1/trends?limit=100` | 247.68 ms | 463.93 ms | 571.16 ms |
| `/v1/search?q=python&limit=100` | 199.49 ms | 311.57 ms | 501.94 ms |
| `/metrics` | 31.85 ms | 76.81 ms | 88.10 ms |

All 240 requests returned successfully; the container stayed healthy and emitted no
application exceptions. These are concurrent end-to-end response times on a
development machine, including JSON serialization and connection contention. They
are not service-level objectives.

## Residual limits

- Clustering is intentionally sequential inside a batch because item N must see the
  story assignment made for item N-1. A rollback-only run over 100 unique items used
  302 SQL commands and 517.44 ms. Batch and cycle ceilings bound this cost. Rework it
  only if observed backlog latency becomes unacceptable.
- Substring search will need a measured `pg_trgm` evaluation as the archive grows.
- Metrics and SSE are process-local; multiple API workers do not aggregate either.
- No base-image vulnerability scanner was available. Python advisories were scanned
  separately and are covered in `docs/security-audit.md`.
