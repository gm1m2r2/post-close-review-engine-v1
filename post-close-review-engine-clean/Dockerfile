# =============================================================================
# Opendoor Review Engine — production container
# =============================================================================
# Single image, multi-purpose. The entrypoint is the `review-engine` CLI;
# Kubernetes deployments choose the subcommand (server, scheduler, etc.) via
# the `command:` field.
#
# Build: docker build -t opendoor/review-engine:latest .
# Run server: docker run -p 8080:8080 opendoor/review-engine:latest server
# Run scheduler: docker run opendoor/review-engine:latest scheduler

FROM python:3.11-slim AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# Minimal system deps. snowflake-connector-python needs libssl, gcc transient.
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        gcc \
        libssl3 \
    && rm -rf /var/lib/apt/lists/*

# Non-root runtime user
RUN groupadd -r app && useradd -r -g app -d /app -s /sbin/nologin app

WORKDIR /app

# Install Python deps first for layer caching
COPY requirements.txt ./
RUN pip install -r requirements.txt

# Application source
COPY src/ ./src/
COPY config/ ./config/
COPY sql/ ./sql/
COPY pyproject.toml ./

# CLI shim — `review-engine <subcommand>`
RUN pip install -e .

# Drop privileges
RUN chown -R app:app /app
USER app

EXPOSE 8080

# Default to the HTTP server. Kubernetes overrides this for the scheduler pod.
ENTRYPOINT ["review-engine"]
CMD ["server"]

# Healthcheck for orchestrators that use the Docker-native one
HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
    CMD curl -fsS http://localhost:8080/healthz || exit 1
