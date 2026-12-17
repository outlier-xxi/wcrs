FROM ghcr.io/astral-sh/uv:python3.14-bookworm-slim
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
COPY alembic.ini ./
COPY migrations migrations
COPY src src
ENV UV_NO_SYNC=1 UV_CACHE_DIR=/tmp/uv
USER 65534:65534
