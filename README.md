# Tech Signals API

An API that continuously watches technology sources, groups what they are talking about into
stories, and scores which of those stories are trending or *starting* to trend.

> Work in progress. Full documentation lands with the final block.

## Quick start

```bash
cp .env.example .env
# set POSTGRES_PASSWORD and POSTGRES_SUPERUSER_PASSWORD to real values;
# the stack refuses to start without them
docker compose up --build

curl http://127.0.0.1:8000/health
curl http://127.0.0.1:8000/health/ready
```

`docker compose up` starts three things: PostgreSQL, a one-shot `migrate` job that applies the
Alembic migrations, and the API. The API connects with an unprivileged role created on first
boot — never the cluster superuser.

## Local development

```bash
python -m venv .venv
.venv/bin/pip install -e ".[dev]"

docker compose up -d postgres     # the suite uses the <POSTGRES_DB>_test database
REQUIRE_DB=1 .venv/bin/pytest     # REQUIRE_DB=1 turns a missing database into a failure
.venv/bin/ruff check .
.venv/bin/mypy
```

Database tests are skipped when PostgreSQL is unreachable, so `pytest` alone always runs.
