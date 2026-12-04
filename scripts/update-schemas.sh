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
# describe another checkout's code. Each container must also carry the
# versions constraints-api.txt pins — the versions CI's spec gates install
# — and the script checks that before fetching: a container whose versions
# differ from the pin is named and its spec left as it was. Rebuild such a
# service
# (`wip-deploy rebuild <svc>`) and run this again. Override with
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

# The versions constraints-api.txt pins, as "name==version" specs, plus the
# package names among them. Each container's own installed versions are read
# below, before its spec is fetched.
PIN_FILE="$REPO_ROOT/constraints-api.txt"
if [ ! -f "$PIN_FILE" ]; then
  echo "ERROR: $PIN_FILE not found — it names the versions the spec gates install" >&2
  exit 1
fi
PIN_SPECS=()
# `|| [ -n "$line" ]` keeps a last line the file left unterminated.
while IFS= read -r line || [ -n "${line}" ]; do
  case "$line" in
    '' | '#'*) ;;
    *==*) PIN_SPECS+=("$line") ;;
  esac
done <"$PIN_FILE"
if [ ${#PIN_SPECS[@]} -eq 0 ]; then
  echo "ERROR: $PIN_FILE holds no name==version line" >&2
  exit 1
fi
PIN_NAMES=()
for spec in "${PIN_SPECS[@]}"; do
  PIN_NAMES+=("${spec%%==*}")
done

# One "name=version" line per argument, "name=not-installed" when the image
# has no such package. Runs in the image's own Python, which is where the
# service's FastAPI came from.
VERSION_PROBE='
import importlib.metadata as metadata, sys

for name in sys.argv[1:]:
    try:
        print(name + "=" + metadata.version(name))
    except metadata.PackageNotFoundError:
        print(name + "=not-installed")
'

failed=0
saved=0
for entry in $SERVICES; do
  name="${entry%%:*}"
  port="${entry##*:}"
  container="${CONTAINER_PREFIX}${name}"
  out="${SCHEMA_DIR}/${name}.json"
  printf "  %-20s %s ... " "$name" "${container}:${port}"

  # The image must be built on the current pin: the document it serves comes
  # from its own FastAPI, while the spec gates build theirs at the pinned
  # versions. Fetching from an image behind the pin would leave schemas/
  # holding another generation's document, which the gates then disagree with
  # on a diff no edit explains.
  if ! installed="$(podman exec "${container}" python -c "${VERSION_PROBE}" "${PIN_NAMES[@]}" 2>/dev/null)"; then
    echo "FAILED (cannot read package versions from ${container})"
    failed=$((failed + 1))
    continue
  fi

  stale=""
  for spec in "${PIN_SPECS[@]}"; do
    pkg="${spec%%==*}"
    want="${spec#*==}"
    got="$(printf '%s\n' "${installed}" | awk -F= -v pkg="${pkg}" '$1 == pkg { print $2 }')"
    if [ "${got}" != "${want}" ]; then
      stale="${stale:+${stale}, }${pkg} ${got:-not-reported} != pin ${want}"
    fi
  done
  if [ -n "${stale}" ]; then
    echo "STALE IMAGE (${stale}) — not fetched, keeping the existing spec"
    echo "                      rebuild it on the pin: wip-deploy rebuild ${name}"
    failed=$((failed + 1))
    continue
  fi

  # Run curl inside the container; capture stdout to the host file.
  # `podman exec` has no -q flag — use --no-trunc=false isn't a thing
  # either; just pipe and check the exit code.
  if podman exec "${container}" curl -sf "http://localhost:${port}/openapi.json" > "${out}.tmp" 2>/dev/null \
     && [ -s "${out}.tmp" ]; then
    mv "${out}.tmp" "${out}"
    saved=$((saved + 1))
    echo "OK ($(wc -c < "${out}" | tr -d ' ') bytes)"
  else
    rm -f "${out}.tmp"
    echo "FAILED (keeping existing ${out} if present)"
    failed=$((failed + 1))
  fi
done

echo
echo "Schemas saved to: $SCHEMA_DIR ($saved of 5 refreshed)"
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
  echo "WARNING: $failed of 5 services kept their existing spec. For a container" >&2
  echo "         that did not answer, check 'podman ps' for ${CONTAINER_PREFIX}*;" >&2
  echo "         for a STALE IMAGE line, rebuild that service on the pin." >&2
  exit 1
fi
