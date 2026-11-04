# stardb: the API (port 8000) and the dashboard (port 8050) in one container.
#
#   docker compose up --build        then open http://127.0.0.1:8050/
#
# The database and the PHOENIX model cache live in ./data on the host (mounted at /app/data), not in the image.
FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.13.6 /uv /usr/local/bin/uv

# artefact is installed from GitHub, which needs git
RUN apt-get update && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

# numba (used by artefact) keeps its compiled code in a place the non-root user can write
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PYTHONUNBUFFERED=1 \
    NUMBA_CACHE_DIR=/tmp/numba \
    STARDB_HOST=0.0.0.0 \
    STARDB_DB=/app/data/stardb.sqlite

WORKDIR /app

# dependencies first, so a code change does not reinstall them
COPY pyproject.toml uv.lock CLAUDE.md ./
RUN uv sync --frozen --no-dev --no-install-project

# the project itself, installed in place: the code finds config/ next to src/
COPY src ./src
COPY config ./config
COPY migrations ./migrations
COPY scripts ./scripts
RUN uv sync --frozen --no-dev

RUN useradd --create-home stardb && mkdir -p /app/data && chown stardb /app/data
USER stardb

ENV PATH="/app/.venv/bin:$PATH"
EXPOSE 8000 8050
VOLUME /app/data

HEALTHCHECK --interval=30s --timeout=10s --start-period=40s --retries=3 \
    CMD ["python", "-m", "stardb.serve", "check"]

CMD ["python", "-m", "stardb.serve"]
