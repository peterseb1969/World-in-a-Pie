#!/usr/bin/env bash
# Type-check a component's or library's Python source with mypy, as the gate
# does: the repo's [tool.mypy] config, a pinned mypy, and no error allowed.
#
#   scripts/check-types.sh <name>...       check each named source tree
#   scripts/check-types.sh --install <name>...
#                                          first install the pinned mypy into
#                                          that environment (CI does this)
#   scripts/check-types.sh --is-gated <name>
#                                          exit 0 if <name> is gated, 1 if not
#   scripts/check-types.sh --list          print the gated names
#
# Run it in the environment the component's tests run in, with its
# requirements installed: the repo's .venv unless PYTHON names another. Each
# component installs wip-auth from this checkout (-e ../../libs/wip-auth), so
# its calls into the library are checked against the library as it is here. Where an import is not installed, mypy reads it
# as Any (ignore_missing_imports) and checks less, without saying so.
#
# The version is pinned because the gate compares output: a mypy release
# changes what it reports, and an unpinned one would fail pushes that changed
# nothing. Bump it deliberately, in a commit that also clears what the new
# version reports.
set -euo pipefail

MYPY_VERSION="2.4.0"

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

# Name -> source tree, relative to the repo root.
gated_path() {
    case "$1" in
        wip-auth) echo "libs/wip-auth/src" ;;
        deployer) echo "deployer/src" ;;
        registry | def-store | template-store | document-store | reporting-sync \
            | ingest-gateway | mcp-server | auth-gateway) echo "components/$1/src" ;;
        *) return 1 ;;
    esac
}

GATED=(wip-auth registry def-store template-store document-store reporting-sync
       ingest-gateway mcp-server auth-gateway deployer)

# The repo's venv, where CI and wip-test.sh both install a component's
# requirements; PYTHON overrides it.
if [[ -z "${PYTHON:-}" ]]; then
    if [[ -x "$REPO_ROOT/.venv/bin/python" ]]; then
        PYTHON="$REPO_ROOT/.venv/bin/python"
    else
        PYTHON=python3
    fi
fi

usage() {
    sed -n '2,11p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    exit 2
}

[[ $# -ge 1 ]] || usage

case "$1" in
    --list)
        printf '%s\n' "${GATED[@]}"
        exit 0
        ;;
    --is-gated)
        [[ $# -eq 2 ]] || usage
        gated_path "$2" >/dev/null
        exit $?
        ;;
    --install)
        shift
        [[ $# -ge 1 ]] || usage
        "$PYTHON" -m pip install -q "mypy==$MYPY_VERSION"
        ;;
    -*)
        usage
        ;;
esac

installed="$("$PYTHON" -m mypy --version 2>/dev/null | awk '{print $2}' || true)"
if [[ "$installed" != "$MYPY_VERSION" ]]; then
    echo "check-types: mypy ${installed:-is not installed} here; the gate runs mypy $MYPY_VERSION." >&2
    echo "  Install it: $PYTHON -m pip install mypy==$MYPY_VERSION" >&2
    exit 2
fi

status=0
for name in "$@"; do
    if ! path="$(gated_path "$name")"; then
        echo "check-types: '$name' is not a gated source tree (gated: ${GATED[*]})" >&2
        exit 2
    fi
    echo "check-types: $path (mypy $MYPY_VERSION)"
    if ! (cd "$REPO_ROOT" && "$PYTHON" -m mypy "$path" --config-file pyproject.toml); then
        status=1
    fi
done
exit $status
