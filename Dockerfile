# syntax=docker/dockerfile:1

# ---------- build stage: resolve and install dependencies ----------
FROM python:3.12-slim AS builder

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /build

# Dependencies are installed from the project metadata alone (only
# app/__init__.py is present, for the dynamic version), so editing source code
# does not invalidate the layer that downloads FastAPI, SQLAlchemy and asyncpg.
COPY pyproject.toml README.md ./
COPY app/__init__.py ./app/__init__.py
RUN python -m venv /opt/venv \
 && /opt/venv/bin/pip install --no-cache-dir .

COPY app ./app
RUN /opt/venv/bin/pip install --no-cache-dir --no-deps --force-reinstall .

# ---------- runtime stage ----------
FROM python:3.12-slim AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/opt/venv/bin:$PATH"

# Run as an unprivileged user: a bug in feed or HTML parsing should not have
# root inside the container.
RUN groupadd --system --gid 10001 app \
 && useradd --system --uid 10001 --gid app --no-create-home app

WORKDIR /srv

# Everything stays root-owned and read-only to the runtime user, so a future
# file-write bug cannot drop a module next to the code that gets imported.
COPY --from=builder /opt/venv /opt/venv
# Alembic assets are not part of the wheel, so they are copied explicitly.
COPY alembic.ini ./alembic.ini
COPY migrations ./migrations
COPY docker/entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod 0755 /usr/local/bin/entrypoint.sh

USER app
EXPOSE 8000

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
CMD ["api"]
