FROM python:3.12-slim AS builder

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

COPY --from=ghcr.io/astral-sh/uv:0.12.17 /uv /uvx /bin/

WORKDIR /app

# Dependencies first (cached layer), pinned by uv.lock including all extras.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --all-extras --no-install-project --no-cache

COPY src ./src
COPY alembic.ini ./
COPY migrations ./migrations
COPY configs ./configs
RUN uv sync --frozen --no-dev --all-extras --no-cache

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    OFFER_WATCHER_ROOT=/app \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app

COPY --from=builder /app/.venv /app/.venv

# Runtime OS dependencies stay in the image, but install only the headless shell
# Playwright actually launches for this application (headless=True, no channel).
RUN apt-get update \
    && apt-get install -y --no-install-recommends libatomic1 ca-certificates \
    && /app/.venv/bin/python -m playwright install --with-deps --only-shell --no-progress chromium \
    && rm -rf /var/lib/apt/lists/* /var/cache/apt/archives/* /root/.cache \
    && chmod -R a+rX /ms-playwright

# Copy frequently-changing application files after the browser layer so code
# changes do not invalidate the browser download layer.
COPY --from=builder /app/src ./src
COPY --from=builder /app/alembic.ini ./
COPY --from=builder /app/migrations ./migrations
COPY --from=builder /app/configs ./configs

RUN useradd --create-home --uid 10001 --shell /usr/sbin/nologin watcher \
    && mkdir -p /app/data /tmp/watcher-data /data \
    && chown -R watcher:watcher /app/data /tmp/watcher-data /data

USER 10001

EXPOSE 8000
STOPSIGNAL SIGTERM

ENTRYPOINT ["watcher"]
CMD ["serve", "--roles", "all"]
