# syntax=docker/dockerfile:1

# --- Stage 1: install dependencies and download the embedding model ---
FROM python:3.11-slim-bookworm AS builder
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev --no-install-project

# Same model as EMBEDDING_MODEL in src/cache/semantic_cache.py, so containers start without a download.
ENV HF_HOME=/opt/hf
RUN .venv/bin/python -c "from sentence_transformers import SentenceTransformer; SentenceTransformer('sentence-transformers/all-MiniLM-L6-v2')"

# --- Stage 2: runtime image, no uv and no build cache ---
FROM python:3.11-slim-bookworm AS runtime
RUN useradd --create-home --uid 10001 appuser
WORKDIR /app

COPY --from=builder /app/.venv ./.venv
COPY --from=builder --chown=appuser:appuser /opt/hf /opt/hf
COPY src ./src

ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HF_HOME=/opt/hf HF_HUB_OFFLINE=1
USER appuser
EXPOSE 8000

# urlopen raises on a 503, which marks the container unhealthy. (The slim image has no curl.)
HEALTHCHECK --interval=10s --timeout=5s --start-period=60s --retries=5 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4)"]

# Secrets come from the environment at run time; none are stored in the image.
CMD ["uvicorn", "src.main:app", "--host", "0.0.0.0", "--port", "8000"]
