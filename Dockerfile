FROM ghcr.io/astral-sh/uv:python3.14-bookworm-slim AS builder

WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY src/ src/
COPY README.md ./
RUN uv sync --frozen --no-dev

FROM python:3.14-slim-bookworm

# postgresql-client-18 to match postgres:18-alpine (db service) — used for pre-migration backups.
# Debian bookworm's default apt repo only has v15, so pull the client from the PGDG repo instead.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl gnupg postgresql-common \
    && /usr/share/postgresql-common/pgdg/apt.postgresql.org.sh -y \
    && apt-get update \
    && apt-get install -y --no-install-recommends postgresql-client-18 \
    && apt-get purge -y --auto-remove curl gnupg \
    && rm -rf /var/lib/apt/lists/*

RUN useradd --create-home --uid 1000 --shell /usr/sbin/nologin anecbot
WORKDIR /app

COPY --from=builder --chown=anecbot:anecbot /app/.venv /app/.venv
COPY --chown=anecbot:anecbot src/ src/
COPY --chown=anecbot:anecbot migrations/ migrations/
COPY --chown=anecbot:anecbot RELEASE_NOTES.md ./

USER anecbot
ENV PATH="/app/.venv/bin:$PATH"

CMD ["python", "-m", "anecbot"]
