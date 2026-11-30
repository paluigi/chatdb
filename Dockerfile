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

EXPOSE 8000

CMD ["uv", "run", "--no-dev", "uvicorn", "chatdb.main:app", "--host", "0.0.0.0", "--port", "8000"]
