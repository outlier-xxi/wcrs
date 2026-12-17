FROM ghcr.io/astral-sh/uv:python3.14-bookworm-slim

WORKDIR /app

ENV UV_LINK_MODE=copy

COPY pyproject.toml uv.lock ./

RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-project --compile-bytecode

COPY alembic.ini ./
COPY migrations migrations
COPY src src

ENV UV_NO_SYNC=1 UV_CACHE_DIR=/tmp/uv

USER 65534:65534
