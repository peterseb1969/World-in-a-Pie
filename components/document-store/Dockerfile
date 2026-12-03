# WIP Document Store Service Dockerfile
FROM docker.io/library/python:3.12-slim

# Set working directory
WORKDIR /app

# Install system dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Copy requirements and install dependencies
# Note: wip-auth is mounted and installed at runtime via docker-compose
COPY requirements-docker.txt .
# The repo's constraints-api.txt pins FastAPI and pydantic for every pip
# install in this image, the ones that follow included: the served OpenAPI
# document comes from them, and CI compares it with schemas/ on the same
# versions. The build scripts copy the file into this build context.
COPY constraints-api.txt .
ENV PIP_CONSTRAINT=/app/constraints-api.txt
RUN pip install --no-cache-dir -r requirements-docker.txt

# Copy application source
COPY src/ /app/src/

# Set Python path. Unbuffered output: stdout is a pipe in the container, so
# buffered print() lines would reach the log only when the buffer fills or
# the process exits.
ENV PYTHONPATH=/app/src \
    PYTHONUNBUFFERED=1

# Expose port
# Build provenance (CASE-526) — stamped at build time via --build-arg; defaults
# to 'dev' for unstamped/local builds. Surfaced on the service root endpoint's
# `build` block (where wip-auth is available) + as OCI image labels for
# `skopeo`/`podman inspect`.
ARG WIP_BUILD_SHA=dev
ARG WIP_BUILD_STAMP=dev
ARG WIP_IMAGE_TAG=dev
ENV WIP_BUILD_SHA=${WIP_BUILD_SHA} \
    WIP_BUILD_STAMP=${WIP_BUILD_STAMP} \
    WIP_IMAGE_TAG=${WIP_IMAGE_TAG}
LABEL org.opencontainers.image.revision=${WIP_BUILD_SHA} \
      org.opencontainers.image.created=${WIP_BUILD_STAMP} \
      org.opencontainers.image.version=${WIP_IMAGE_TAG}

EXPOSE 8004

# Health check
HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \
    CMD curl -f http://localhost:8004/health || exit 1

# Run the application
CMD ["uvicorn", "document_store.main:app", "--host", "0.0.0.0", "--port", "8004"]
