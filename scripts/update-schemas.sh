#!/usr/bin/env bash
# Fetch OpenAPI specs from running WIP service containers into schemas/.
#
# schemas/ is the single source of truth the two consumers build from: the
# MCP server generates its tool schemas from it, and @wip/client's types are
# hand-written against it — the client's own test compares them with these
# specs, field by field.
#
# Fetching is manual (it needs the containers); being up to date is not
# left to memory: each service's test suite rebuilds its own OpenAPI
# document in process and fails if the committed file differs, naming the
# JSON pointers that moved. A red test there means re-run this script.
#
# Usage: ./scripts/update-schemas.sh
#
# wip-deploy v2 does not publish service ports to the host, so this
# script runs `curl` inside each container via `podman exec`. Containers
# are named per install (`<install>_wip-<svc>`); the install is this
# clone's (.claude/wip-install, written by setup-backend-agent.sh), else
# `default`. That install must mount THIS clone's source, or the specs
# describe another checkout's code. Its images must also be built under
# the current constraints-api.txt (the FastAPI/pydantic pins CI tests with):
# after a pin bump, rebuild them before running this. Override with
# CONTAINER_PREFIX:
#
#     CONTAINER_PREFIX=tc01_wip- ./scripts/update-schemas.sh
#

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
INSTALL="$(head -1 "$REPO_ROOT/.claude/wip-install" 2>/dev/null | tr -d '[:space:]' || true)"
CONTAINER_PREFIX="${CONTAINER_PREFIX:-${INSTALL:-default}_wip-}"
SCHEMA_DIR="$REPO_ROOT/schemas"
mkdir -p "$SCHEMA_DIR"

# service-name:internal-port — port is the one the service listens on
# inside its container, NOT the (now unpublished) host port.
SERVICES="registry:8001 def-store:8002 template-store:8003 document-store:8004 reporting-sync:8005"

if ! command -v podman >/dev/null 2>&1; then
  echo "ERROR: podman not found on PATH" >&2
  exit 1
fi

failed=0
for entry in $SERVICES; do
  name="${entry%%:*}"
  port="${entry##*:}"
  container="${CONTAINER_PREFIX}${name}"
  out="${SCHEMA_DIR}/${name}.json"
  printf "  %-20s %s ... " "$name" "${container}:${port}"

  # Run curl inside the container; capture stdout to the host file.
  # `podman exec` has no -q flag — use --no-trunc=false isn't a thing
  # either; just pipe and check the exit code.
  if podman exec "${container}" curl -sf "http://localhost:${port}/openapi.json" > "${out}.tmp" 2>/dev/null \
     && [ -s "${out}.tmp" ]; then
    mv "${out}.tmp" "${out}"
    echo "OK ($(wc -c < "${out}" | tr -d ' ') bytes)"
  else
    rm -f "${out}.tmp"
    echo "FAILED (keeping existing ${out} if present)"
    failed=$((failed + 1))
  fi
done

echo
echo "Schemas saved to: $SCHEMA_DIR"
echo "Next steps:"
echo "  MCP server:   cd components/mcp-server && python -m scripts.generate_schemas"
echo "  @wip/client:  edit libs/wip-client/src/types/ by hand, then"
echo "                cd libs/wip-client && npm test:"
echo "                tests/types-match-schemas.test.ts compares them with these specs."
echo "                Its generator (npm run generate-types) writes"
echo "                src/types/generated/, which the library neither commits nor"
echo "                imports, so running it refreshes no type the client ships."

if [ "$failed" -gt 0 ]; then
  echo
  echo "WARNING: $failed of 5 services failed. Check 'podman ps' for ${CONTAINER_PREFIX}* containers." >&2
  exit 1
fi
