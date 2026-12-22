FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    OFFER_WATCHER_ROOT=/app

COPY --from=ghcr.io/astral-sh/uv:0.12.17 /uv /uvx /bin/

WORKDIR /app

# Dependencies first (cached layer), pinned by uv.lock including all extras.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --all-extras --no-install-project

COPY src ./src
COPY alembic.ini ./
COPY migrations ./migrations
COPY configs ./configs
RUN uv sync --frozen --no-dev --all-extras

# Playwright's bundled Node driver needs libatomic1 before `--with-deps` can
# run its own apt-get step (python:3.12-slim does not ship it).
RUN apt-get update \
    && apt-get install -y --no-install-recommends libatomic1 ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Playwright Chromium with OS dependencies; world-readable for the non-root user.
RUN uv run --no-sync python -m playwright install chromium --with-deps \
    && chmod -R a+rX /ms-playwright

RUN useradd --create-home --uid 10001 --shell /usr/sbin/nologin watcher \
    && mkdir -p /app/data /tmp/watcher-data /data \
    && chown -R watcher:watcher /app/data /tmp/watcher-data /data

ENV PATH="/app/.venv/bin:$PATH"

USER 10001

EXPOSE 8000
STOPSIGNAL SIGTERM

# `watcher` is the console script from pyproject; exec-form PID 1 receives SIGTERM
# and RoleRunner stops workers, closes Chromium and releases leases before exit.
ENTRYPOINT ["watcher"]
CMD ["serve", "--roles", "all"]
