# avalanchedb: one image for the API (port 8000) with the dashboard (port 8050), and for the job worker.
#
#   docker compose up --build        then open http://127.0.0.1:8050/
#   docker compose --profile worker up -d     also run the jobs in a separate worker (AVALANCHEDB_JOBS=external)
#
# The database lives in ./data on the host (mounted at /app/data), or in PostgreSQL; the PHOENIX grid is in the image
# (config/phoenix_grid.npz). The base image is pinned by digest: to update it, pull python:3.12-slim, copy its new
# digest here (`docker inspect --format '{{index .RepoDigests 0}}' python:3.12-slim`), rebuild and run the tests.

# --- build: needs git (artefact is installed from GitHub); none of this reaches the final image -------------------
FROM python:3.12-slim@sha256:b18b261e1b4974b4f321451ad5251ded85abb22c2b8b262da527dda1d031ab30 AS build

COPY --from=ghcr.io/astral-sh/uv:0.13.6 /uv /usr/local/bin/uv

RUN apt-get update && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

# a dependency (miepython) lists matplotlib for its plotting helpers, which nothing here uses: leave it and the
# libraries only it needs out of the image
ENV SKIP="--no-install-package matplotlib --no-install-package contourpy --no-install-package kiwisolver --no-install-package fonttools"

WORKDIR /app

# dependencies first, so a code change does not reinstall them
COPY pyproject.toml uv.lock CLAUDE.md ./
RUN uv sync --frozen --no-dev --no-install-project $SKIP

# the project itself, installed in place: the code finds config/ and migrations/ next to src/
COPY src ./src
COPY config ./config
COPY migrations ./migrations
COPY scripts ./scripts
RUN uv sync --frozen --no-dev $SKIP

# files that are never read when the app runs: the libraries' own test suites (astropy imports its `tests` package,
# so that one stays), browser source maps, type stubs and C / C++ sources
RUN find .venv -type d -name tests ! -path '*/site-packages/astropy/tests' -prune -exec rm -rf {} + \
    && find .venv -type f \( -name '*.map' -o -name '*.pyi' -o -name '*.pyx' -o -name '*.pxd' \
        -o -name '*.h' -o -name '*.hpp' -o -name '*.c' -o -name '*.cpp' \) -delete

# --- run: Python and the finished environment only ----------------------------------------------------------------
FROM python:3.12-slim@sha256:b18b261e1b4974b4f321451ad5251ded85abb22c2b8b262da527dda1d031ab30

# Claude Code, which reads papers that have no CSV (src/avalanchedb/ingest/extract.py). Left out unless asked for:
#   INSTALL_CLAUDE_CODE=1 docker compose build
# It comes from Anthropic's signed apt repository; the build stops if the signing key is not the published one.
# Rebuild with --no-cache to get a newer version. Sign-in is given at run time, never built into the image.
ARG INSTALL_CLAUDE_CODE=0
RUN if [ "$INSTALL_CLAUDE_CODE" = "1" ]; then \
        apt-get update && apt-get install -y --no-install-recommends ca-certificates curl gnupg \
        && install -d -m 0755 /etc/apt/keyrings \
        && curl -fsSL https://downloads.claude.ai/keys/claude-code.asc -o /etc/apt/keyrings/claude-code.asc \
        && gpg --show-keys --with-colons /etc/apt/keyrings/claude-code.asc \
           | grep -q "^fpr:::::::::31DDDE24DDFAB679F42D7BD2BAA929FF1A7ECACE:" \
        && echo "deb [signed-by=/etc/apt/keyrings/claude-code.asc] https://downloads.claude.ai/claude-code/apt/stable stable main" \
           > /etc/apt/sources.list.d/claude-code.list \
        && apt-get update && apt-get install -y --no-install-recommends claude-code \
        && apt-get purge -y --auto-remove curl gnupg \
        && rm -rf /var/lib/apt/lists/*; \
    fi

# an unprivileged user that owns nothing and has no home: the root filesystem can then be read-only. The code is
# root-owned and cannot be changed by the application; only /app/data and /tmp are written.
RUN useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin avalanchedb \
    && mkdir -p /app/data && chown avalanchedb /app/data

COPY --from=build /app /app

# numba (used by artefact) and astropy keep caches: put them, and HOME, in /tmp
ENV PYTHONUNBUFFERED=1 \
    HOME=/tmp \
    DISABLE_AUTOUPDATER=1 \
    NUMBA_CACHE_DIR=/tmp/numba \
    XDG_CACHE_HOME=/tmp/cache \
    PATH="/app/.venv/bin:$PATH" \
    AVALANCHEDB_HOST=0.0.0.0 \
    AVALANCHEDB_DB=/app/data/avalanchedb.sqlite

WORKDIR /app
USER avalanchedb
EXPOSE 8000 8050
VOLUME /app/data

HEALTHCHECK --interval=30s --timeout=10s --start-period=40s --retries=3 \
    CMD ["python", "-m", "avalanchedb.serve", "check"]

CMD ["python", "-m", "avalanchedb.serve"]
