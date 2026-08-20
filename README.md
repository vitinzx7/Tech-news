# Tech Signals

Tech Signals is a read-only API that continuously monitors technology sources,
groups independent reports of the same event into Stories, and ranks what is
trending or beginning to gain momentum.

It is not only a link aggregator. Source diversity, activity velocity, recency,
engagement and source credibility all contribute to the signal exposed by the API.
The MVP runs without paid APIs, language models or external message brokers.

## Current status

- Functional modular monolith built with FastAPI, PostgreSQL and SQLAlchemy 2.
- Four collector implementations and 14 seeded sources.
- Continuous collection, normalization, deduplication, clustering, topic
  classification and trend calculation.
- REST API, Server-Sent Events (SSE), JSON metrics and structured logs.
- 429 automated tests passing against PostgreSQL in the current checkout.
- Docker Compose stack with a separate migration job and an unprivileged API role.

The application includes a same-origin web interface at
[http://127.0.0.1:8000/](http://127.0.0.1:8000/) to read recent stories, trend
rankings, topic filters and grouped source links. The interactive API interface
remains available at [http://127.0.0.1:8000/docs](http://127.0.0.1:8000/docs).

## Architecture

```text
Configured sources
       |
       v
Collectors + guarded HTTP client
       |
       v
RawItem -> normalization -> NormalizedItem
                              |
                              v
                  same-source deduplication
                              |
                              v
             Story clustering + topic rules
                              |
                              v
                    metric-based trend engine
                              |
                              v
                       PostgreSQL
                              |
                              v
                  REST API + SSE + metrics
```

The application is a modular monolith. Network access, persistence, domain models,
algorithms and HTTP schemas have separate modules, but they deploy as one API process
and one PostgreSQL database. See [Architecture](docs/architecture.md) for transaction
boundaries, algorithms and module ownership.

## Quick start

Requirements:

- Docker Engine with Docker Compose v2
- free local ports `8000` and `5433` unless overridden

Create local configuration and replace both password placeholders with strong,
distinct values:

```bash
cp .env.example .env
docker compose up --build
```

Do not commit `.env`, paste it into issues, or send it to an AI. The repository
already ignores it, but a secret exposed in terminal/editor history must still be
rotated.

The stack starts:

1. PostgreSQL on `127.0.0.1:5433`;
2. a one-shot `migrate` container that runs `alembic upgrade head`;
3. the API on `127.0.0.1:8000`.

Verify the running system:

```bash
curl --fail http://127.0.0.1:8000/health
curl --fail http://127.0.0.1:8000/health/ready
curl --fail 'http://127.0.0.1:8000/v1/stories?limit=5'
curl --fail http://127.0.0.1:8000/metrics
```

Useful local interfaces:

- News interface: <http://127.0.0.1:8000/>
- Swagger UI: <http://127.0.0.1:8000/docs>
- OpenAPI document: <http://127.0.0.1:8000/openapi.json>
- Live SSE stream: <http://127.0.0.1:8000/v1/stream>

Stop the stack without deleting collected data:

```bash
docker compose down
```

## Public API

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/health` | Process liveness |
| `GET` | `/health/ready` | Database-backed readiness |
| `GET` | `/metrics` | Bounded process-local operational metrics |
| `GET` | `/v1/trends` | Stories ordered by trend score |
| `GET` | `/v1/rising` | Stories ordered by rising score |
| `GET` | `/v1/stories` | Stories ordered by recent activity |
| `GET` | `/v1/stories/{id}` | One Story with source and item evidence |
| `GET` | `/v1/topics` | Topic catalogue and Story counts |
| `GET` | `/v1/topics/{topic}/trends` | Trends inside one topic |
| `GET` | `/v1/sources` | Configured source catalogue and counts |
| `GET` | `/v1/search?q=...` | Case-insensitive headline search |
| `GET` | `/v1/stream` | Live Story and trend state changes over SSE |

List endpoints accept bounded `limit` values and opaque keyset cursors. Depending on
the endpoint, filters include `topic`, `source`, `status` and timezone-aware `since`.
Follow the returned `next_cursor`; clients should not construct cursors themselves.

Example:

```bash
curl --get http://127.0.0.1:8000/v1/trends \
  --data-urlencode 'topic=programming' \
  --data-urlencode 'limit=10'
```

SSE clients should reconnect after disconnects, but the MVP does not replay missed
events:

```bash
curl -N http://127.0.0.1:8000/v1/stream
```

Possible event names are `story.created`, `story.updated`, `trend.rising`,
`trend.trending` and `trend.cooling`.

## Collectors

| Collector | Input |
| --- | --- |
| Hacker News | top/new/best listing and item detail endpoints |
| GitHub | public repository releases, optionally authenticated |
| RSS/Atom | technology publications and official project blogs |
| Bluesky | configured public feeds |

Sources are rows in `sources`; each row chooses a collector, JSON configuration,
poll interval, enabled state and credibility weight. The seed migration supplies 14
working defaults. `GITHUB_TOKEN` is optional and only increases GitHub's request
quota. It does not enable any paid service.

Every collector uses the shared guarded HTTP client. Schemes, DNS answers, redirects,
credentials, response sizes, retries, concurrency and total duration are bounded.

## Configuration

All settings come from environment variables, optionally loaded from `.env`.
Important values are listed below; bounds and complete defaults live in
[`app/core/config.py`](app/core/config.py).

| Variable | Purpose |
| --- | --- |
| `POSTGRES_PASSWORD` | Password for the non-superuser application role; required |
| `POSTGRES_SUPERUSER_PASSWORD` | Bootstrap-only cluster password; required by Compose |
| `POSTGRES_DB`, `POSTGRES_USER` | Application database and role names |
| `ENVIRONMENT` | `local`, `test` or `production` |
| `DEBUG` | Must be `false` in production |
| `GITHUB_TOKEN` | Optional collector quota increase |
| `SCHEDULER_ENABLED` | Enables continuous collection and processing |
| `LOG_JSON`, `LOG_LEVEL` | Structured logging controls |
| `API_PORT`, `POSTGRES_PORT` | Loopback host ports used by Compose |

`DB_ECHO=true` logs SQL parameters and must not be enabled in production because
collected content can appear in those parameters.

## Local development

Python 3.12 or newer is required.

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'

docker compose up -d postgres
REQUIRE_DB=1 .venv/bin/pytest
.venv/bin/ruff check app tests migrations
.venv/bin/mypy app tests migrations
.venv/bin/alembic check
```

The Compose initialization scripts create `<POSTGRES_DB>_test` when
`CREATE_TEST_DATABASE=true`. Database tests otherwise skip if PostgreSQL is absent;
`REQUIRE_DB=1` converts that condition into a failure and is the recommended CI mode.

Run the complete application through Compose for integration checks. Do not run a
second local scheduler against the same database unless testing source leases.

## Security model

- The public API is read-only and has no admin or mutation routes.
- The API database role is not a PostgreSQL superuser.
- Collector URLs pass SSRF defenses and response resource limits.
- External text and arrays are bounded before storage and by database constraints.
- Source claims, normalization, clustering and trend runs have database concurrency
  controls.
- Secrets remain in environment configuration and are redacted by Pydantic.
- The container runs as a non-root user with dropped capabilities and
  `no-new-privileges`.

Internet deployments still require TLS, connection/rate limits and access policy at
a trusted reverse proxy. Restrict `/metrics` if source names and operational state
must not be public. See [Security audit](docs/security-audit.md).

## Known limitations

- Deduplication and clustering are lexical. They do not fully understand semantic
  opposites or near-identical entity names such as OpenSSL and OpenSSH.
- Topic classification is deterministic keyword/phrase matching, not a semantic
  classifier.
- SSE and metrics are process-local and have no cross-replica replay or aggregation.
- Search uses bounded `%ILIKE%`; evaluate PostgreSQL trigram search only when measured
  corpus growth requires it.
- Clustering is sequential inside a bounded batch so each item sees earlier
  assignments.
- There is no authentication system, source-management API or data retention job in
  the MVP. The included web interface is read-only and consumes the same public
  endpoints documented below.

## Documentation

- [Architecture and algorithms](docs/architecture.md)
- [Consolidated security audit](docs/security-audit.md)
- [Measured performance audit](docs/performance-audit.md)
- [Implementation handoff](implementation-handoff.md)

## License

[MIT](LICENSE)
