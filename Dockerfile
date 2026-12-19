FROM python:3.11-slim

# uv for fast, locked dependency installation from uv.lock
COPY --from=ghcr.io/astral-sh/uv:0.13.8 /uv /uvx /bin/

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Install locked third-party dependencies first (cached layer)
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

# Install the application package itself
COPY src ./src
COPY README.md LICENSE ./
RUN uv sync --frozen --no-dev

# Default mount points (spec section 6): curated metadata and app state
RUN mkdir -p /app/metadata /app/data

# Image metadata, as used by Docker Hub. Version and revision are passed at build
# time (--build-arg VERSION=v0.1.0 --build-arg REVISION=$(git rev-parse HEAD)); they
# sit after the build steps so that changing them never invalidates a cached layer.
ARG VERSION=dev
ARG REVISION=unknown
LABEL org.opencontainers.image.title="ChatDB" \
      org.opencontainers.image.description="Chat with your database: natural-language questions answered with strictly read-only SQL" \
      org.opencontainers.image.source="https://github.com/paluigi/chatdb" \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${REVISION}"

EXPOSE 8000

# The environment is already installed, so start the server from it directly:
# `uv run` would re-check the lockfile and rebuild the project on every start.
CMD ["/app/.venv/bin/uvicorn", "chatdb.main:app", "--host", "0.0.0.0", "--port", "8000"]
