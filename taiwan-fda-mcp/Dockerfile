# path: Dockerfile
# brief: Non-root container for the shared HTTP MCP service (ADR-0010 Model B).

# Pinned by version tag AND digest, so a rebuild gives the same image. The
# unversioned `python3.13-bookworm-slim` tag is frozen at uv 0.9.30 (Debian 12,
# 2023 ca-certificates) and uv no longer publishes bookworm images. Dependabot
# (docker ecosystem) moves this pin; see DEPLOYMENT.md "Rebuilding the image".
FROM ghcr.io/astral-sh/uv:0.13.10-python3.13-trixie-slim@sha256:00e2b362982a5ce19eb3a51453ed76af92ccaaedccc0236fae83b27d994ae0f3

# Non-root runtime user (security invariant #3).
RUN useradd --create-home --uid 10001 appuser
WORKDIR /app

# Install deps first (cached layer), then the project.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY . .
RUN uv sync --frozen --no-dev \
    && chown -R appuser:appuser /app

# On-disk cache root for the stores (Dataset 37/42 + NHI). docker-compose mounts
# a named volume here so the 92 MB NHI payload (and the Dataset caches) survive
# redeploys instead of cold-downloading on the first query every time. Created
# appuser-owned so the fresh named volume inherits a writable owner.
RUN mkdir -p /cache && chown appuser:appuser /cache

# Shared-service defaults; 0.0.0.0 binds all interfaces INSIDE the container
# (the port is never published to the host — see docker-compose.yml).
ENV MCP_TRANSPORT=http \
    MCP_HTTP_HOST=0.0.0.0 \
    MCP_HTTP_PORT=8765 \
    MCP_HTTP_PATH=/mcp/ \
    UV_NO_SYNC=1

USER appuser
EXPOSE 8765
CMD ["uv", "run", "taiwan-fda-mcp-server"]
