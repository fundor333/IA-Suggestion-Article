# syntax=docker/dockerfile:1

# ---- build: resolve the locked dependencies into a virtual environment
FROM ghcr.io/astral-sh/uv:python3.13-bookworm-slim AS builder
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=0
WORKDIR /app
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --locked --no-install-project --no-dev
COPY . /app
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable

# ---- runtime: same Python, only the virtual environment, unprivileged user
FROM python:3.13-slim-bookworm
RUN groupadd --system --gid 1000 gazzetta \
    && useradd --system --uid 1000 --gid gazzetta --create-home --home-dir /home/gazzetta gazzetta \
    && mkdir -p /data /output /config \
    && chown gazzetta:gazzetta /data /output
COPY --from=builder --chown=gazzetta:gazzetta /app/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    GAZZETTA_CONFIG=/config/config.toml \
    GAZZETTA_DATA_DIR=/data \
    GAZZETTA_OUTPUT_DIR=/output
# /data holds the database and the embedding model (~0.2 GB, downloaded on first use).
VOLUME ["/data", "/output"]
USER gazzetta
ENTRYPOINT ["gazzetta"]
CMD ["run"]
