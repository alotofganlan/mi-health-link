# syntax=docker/dockerfile:1.7

# -----------------------------------------------------------------------------
# Stage 1: Build wheel and install runtime dependencies into an isolated venv
# -----------------------------------------------------------------------------
FROM python:3.15-slim AS builder

ARG INSTALL_EXTRAS="menstrual-replay"

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /build

COPY pyproject.toml README.md ./
COPY src ./src

RUN set -eu; \
    python -m venv /opt/venv; \
    /opt/venv/bin/pip install --upgrade pip wheel; \
    case "${INSTALL_EXTRAS}" in \
      ""|"menstrual-replay") \
        /opt/venv/bin/pip install ".[menstrual-replay]"; \
        ;; \
      "none") \
        /opt/venv/bin/pip install .; \
        ;; \
      *) \
        /opt/venv/bin/pip install ".[${INSTALL_EXTRAS}]"; \
        ;; \
    esac; \
    /opt/venv/bin/pip uninstall -y pip wheel; \
    find /opt/venv -type d -name "__pycache__" -prune -exec rm -rf {} +


# -----------------------------------------------------------------------------
# Stage 2: Minimal, hardened non-root runtime image
# -----------------------------------------------------------------------------
FROM python:3.15-slim AS runtime

ARG VERSION="0.7.0"
ARG REVISION="unknown"
ARG CREATED=""

LABEL org.opencontainers.image.title="Mi Health Link" \
      org.opencontainers.image.description="Self-hosted Xiaomi Health Cloud sync & MCP server (PostgreSQL / Supabase)" \
      org.opencontainers.image.url="https://github.com/alotofganlan/mi-health-link" \
      org.opencontainers.image.source="https://github.com/alotofganlan/mi-health-link" \
      org.opencontainers.image.documentation="https://github.com/alotofganlan/mi-health-link/blob/main/docs/DOCKER.md" \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${REVISION}" \
      org.opencontainers.image.created="${CREATED}"

ENV PATH="/opt/venv/bin:${PATH}" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOME="/data" \
    XDG_STATE_HOME="/data/state" \
    TZ="Asia/Shanghai" \
    MCP_HOST="0.0.0.0" \
    MCP_PORT="8765" \
    MCP_TRANSPORT="http"

RUN set -eu; \
    apt-get update; \
    DEBIAN_FRONTEND=noninteractive apt-get upgrade -y --no-install-recommends; \
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends ca-certificates tzdata; \
    rm -rf /var/lib/apt/lists/*; \
    groupadd --gid 10001 --system mihealth; \
    useradd --uid 10001 --gid 10001 --system --home-dir /data --shell /usr/sbin/nologin mihealth; \
    mkdir -p /data/state; \
    chown -R 10001:10001 /data; \
    chmod 0700 /data /data/state

COPY --from=builder --chown=0:0 /opt/venv /opt/venv
COPY --chmod=0755 deploy/docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh

USER 10001:10001
WORKDIR /data
VOLUME ["/data"]
EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD ["python", "-c", "import os, urllib.request; port = os.getenv('MCP_PORT', '8765'); urllib.request.urlopen(f'http://127.0.0.1:{port}/health', timeout=3)"]

ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]
CMD ["mcp"]
