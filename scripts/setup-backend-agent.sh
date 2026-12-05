#!/usr/bin/env bash
#
# Set up a cloned WIP repo for a backend coding agent.
#
# Usage (one auto-detecting command — CASE-537):
#   ./scripts/setup-backend-agent.sh [--target local|ssh|http] [--host HOST] [--cert CERT_PATH] [--kb <url>]
#
#   No mode flag — the clone state selects the behavior:
#     • fresh clone (no .mcp.json / .venv) → SET UP: venv, .mcp.json, CLAUDE.md, commands.
#     • already set up                     → RE-SYNC: regenerate the same surfaces (idempotent).
#     • --kb <url>                         → TIER 3: fold KB enablement into the same run (no
#                                            separate step); without it the clone stays tier 2.
#                                            An existing .claude/kb.json keeps every key
#                                            except the two this run sets.
#
# This script:
#   1. Sets up Python venv with a compatible Python (3.11-3.13)
#   2. Generates .mcp.json for the chosen transport
#   3. Generates a backend-focused CLAUDE.md (overwrites any existing)
#   4. Copies backend slash commands to .claude/commands/ (deletes any existing
#      *.md in that directory first — custom commands will be lost)
#   4a. Merges the scaffold's permission/hook baseline into the committed
#       .claude/settings.json on every run (CASE-446, CASE-882): baseline
#       entries added and retired, entries added locally kept;
#       .claude/settings.local.json is never touched
#   4b. Points core.hooksPath at scripts/git-hooks, so the pre-commit hook runs
#       CI's complexity ratchet on each commit (an operator's own hooks path is
#       left alone)
#   5. Verifies MCP connectivity (local target only)
#
# Re-sync (an already-set-up clone, auto-detected — no flag):
#   Re-syncs the propagatable surfaces from the gene pool: slash commands
#   in .claude/commands/, regenerates CLAUDE.md from its template
#   regenerates .mcp.json with current arguments, and re-runs the idempotent
#   wip_mcp install so dependency changes pick up. Preserves: venv (recreates
#   only if missing), .claude/settings.local.json (never touched; the
#   committed .claude/settings.json is merged with the baseline — CASE-882).
#   Run it after a `git pull` brings new docs/slash-commands/backend/*.md or
#   scaffold/templates/ changes — those don't propagate automatically
#   because that directory is generated, not git-tracked.
#   A running session picks up re-copied slash commands automatically — Claude
#   Code live-detects .claude/commands/ edits and re-reads on the next invocation
#   (no /clear). CLAUDE.md and .mcp.json changes, by contrast, take effect only
#   on a next session start.
#

set -euo pipefail

WIP_ROOT="$(cd "$(dirname "$0")/.." && pwd)"

# --- Branch guard (CASE-383) ---
# Canonical BE-YAC gene-pool content lives on develop. Running this script
# from another branch (typically a fresh clone still on main) scaffolds the
# agent with stale slash commands and docs — the 2026-05-14 incident put a
# fresh BE-YAC on pre-v2 setup.md and cost a 30-minute false alarm.

CURRENT_BRANCH="$(git -C "$WIP_ROOT" rev-parse --abbrev-ref HEAD 2>/dev/null || echo unknown)"
if [[ "$CURRENT_BRANCH" != "develop" && "$CURRENT_BRANCH" != "tutorial" && -z "${ALLOW_NON_DEVELOP:-}" ]]; then
    echo "Error: clone is on '$CURRENT_BRANCH' branch, not 'develop'." >&2
    echo "  Canonical BE-YAC work lives on develop." >&2
    echo "  Fix: cd $WIP_ROOT && git checkout develop && git pull" >&2
    echo "  Override (rare): ALLOW_NON_DEVELOP=1 $0 $*" >&2
    exit 1
fi

# --- Parse arguments ---

TARGET="local"
HOST=""
CERT_PATH=""
# REFRESH_MODE is AUTO-DETECTED below from the clone state (CASE-537), not a
# user flag: already-set-up clone (has .mcp.json) → re-sync (true); fresh clone
# → first setup (false). It drives messaging only — every behavioral gate keys
# on KB_OPT_IN / .claude/.session-id.
REFRESH_MODE=false
# Tier-3 (KB) opt-in — CASE-463. Tier 2 (WIP-only) is the default.
KB_URL=""
KB_KEY_FILE=""

while [[ $# -gt 0 ]]; do
    case "$1" in
        --target)
            TARGET="$2"
            shift 2
            ;;
        --host)
            HOST="$2"
            shift 2
            ;;
        --cert)
            CERT_PATH="$2"
            shift 2
            ;;
        --kb)
            KB_URL="$2"
            shift 2
            ;;
        --kb-key)
            KB_KEY_FILE="$2"
            shift 2
            ;;
        -h|--help)
            echo "Usage: $0 [--target local|ssh|http] [--host HOST] [--cert CERT_PATH] [--kb <url>]"
            echo ""
            echo "Set up a WIP repo for a backend coding agent. One auto-detecting command:"
            echo "a fresh clone is set up; an already-set-up clone is re-synced (idempotent)."
            echo ""
            echo "Targets:"
            echo "  local   MCP via stdio to local venv (default)"
            echo "  ssh     MCP via SSH stdio proxy to remote host"
            echo "  http    MCP via HTTP/HTTPS transport to remote host"
            echo ""
            echo "Options:"
            echo "  --host HOST       Remote hostname (required for ssh/http)"
            echo "  --cert CERT_PATH  TLS cert for self-signed HTTPS (auto-detects from data/secrets/)"
            echo "  --kb URL          KB instance URL — makes this clone tier 3 (KB-backed collaboration,"
            echo "                    CASE-463) and folds enablement into this run: writes .claude/kb.json,"
            echo "                    installs the served KB client, drops the /wip-case stub. Idempotent;"
            echo "                    an existing kb.json keeps its other keys. Default is tier 2: WIP-only, no KB."
            echo "                    Scheme optional (kb.prod.internal → https://kb.prod.internal). Give the KB app's"
            echo "                    own origin: a URL that redirects (an app moved to its origin) breaks the client."
            echo "  --kb-key PATH     KB API key file issued with this installation. Required with --kb"
            echo "                    unless .claude/kb.json already records one; no default."
            echo "  -h, --help        Show this help"
            exit 0
            ;;
        *)
            echo "Unknown option: $1"
            echo "Run $0 --help for usage."
            exit 1
            ;;
    esac
done

# Validate arguments
if [[ "$TARGET" == "ssh" || "$TARGET" == "http" ]] && [[ -z "$HOST" ]]; then
    echo "Error: --host is required for --target $TARGET"
    exit 1
fi

# --- Normalize --kb URL scheme (CASE-531) ---
# A scheme-less --kb (e.g. `kb.internal`) makes curl default to http, hit a 308
# redirect, and pipe the redirect HTML into `sh`. Assume https when no scheme.
if [ -n "$KB_URL" ] && [[ "$KB_URL" != *"://"* ]]; then
    KB_URL="https://$KB_URL"
fi

# --- Auto-detect re-sync vs first setup (CASE-537) ---
# The backend scaffold runs in situ on WIP_ROOT (no target-dir arg), so the
# switch is "has this clone already been set up as a BE-YAC", read from a prior
# generated artifact rather than a flag. .mcp.json is the signal: it is written
# ONLY by step 2 of this script, so its presence means a prior setup ran here.
# (Deliberately NOT .venv — a spawn-helper can pre-create .venv before first
# setup, per the wip_mcp note below, so .venv does not imply "already set up".)
if [ -f "$WIP_ROOT/.mcp.json" ]; then
    REFRESH_MODE=true
fi

# --- Tier resolution (CASE-463) ---
# Tier 2 (WIP-only) is the default; tier 3 (KB-backed collaboration) is explicit,
# declared by .claude/kb.json. KB_OPT_IN captures the EXPLICIT tier-3 intent —
# `--kb` passed on this run — which is what drives provisioning (a tier
# transition: tier-2→tier-3, or a re-affirmed tier-3). TIER3 is the resulting
# tier STATE (kb.json present OR --kb given) and gates emitted content. The tier
# is user intent, not generated content; it deliberately does NOT live in
# settings.json, whose scaffold-owned entries are rewritten every run.
KB_CONFIG="$WIP_ROOT/.claude/kb.json"
KB_OPT_IN=false
[ -n "$KB_URL" ] && KB_OPT_IN=true
TIER3=false
[ -f "$KB_CONFIG" ] && TIER3=true
[ -n "$KB_URL" ] && TIER3=true

enable_kb() {
    # Idempotent tier-3 enable: config + served client + case stub + staging note.
    if [ -z "$KB_URL" ] && [ -f "$KB_CONFIG" ]; then
        KB_URL="$(python3 -c "import json;print(json.load(open('$KB_CONFIG'))['kb_app_url'])")"
        KB_KEY_FILE="$(python3 -c "import json;print(json.load(open('$KB_CONFIG'))['kb_api_key_file'])")"
    fi
    if [ -z "$KB_URL" ]; then
        echo "Error: tier-3 enable needs --kb <url> (no existing .claude/kb.json to reuse)."
        exit 1
    fi
    # The KB key is issued with the installation and differs per install, so
    # there is no default to guess: --kb-key, or the file an existing kb.json
    # already records. Checked before kb.json is written, so a bad run leaves
    # the clone as it was.
    if [ -z "$KB_KEY_FILE" ] && [ -f "$KB_CONFIG" ]; then
        KB_KEY_FILE="$(python3 -c "import json;print(json.load(open('$KB_CONFIG')).get('kb_api_key_file',''))" 2>/dev/null || true)"
    fi
    if [ -z "$KB_KEY_FILE" ]; then
        echo "Error: --kb needs --kb-key <path>: the KB API key file issued with this installation." >&2
        echo "       No default is assumed — each installation has its own key." >&2
        exit 1
    fi
    if [ ! -r "$KB_KEY_FILE" ]; then
        echo "Error: KB key file not readable: $KB_KEY_FILE" >&2
        echo "       It is issued when the project is installed; pass its path with --kb-key." >&2
        exit 1
    fi
    mkdir -p "$WIP_ROOT/.claude/commands"
    # Update only the two keys this script owns: kb.json also carries keys
    # set elsewhere (the repo's KB namespace/project tags), and a rewrite
    # from scratch would silently drop them. An unparseable file aborts
    # rather than being overwritten.
    KB_URL="$KB_URL" KB_KEY_FILE="$KB_KEY_FILE" python3 - "$KB_CONFIG" << 'PYEOF'
import json, os, sys
path = sys.argv[1]
data = {}
if os.path.exists(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except ValueError as e:
        sys.exit(f"Error: {path} is not valid JSON ({e}). Fix or remove it, then re-run.")
    if not isinstance(data, dict):
        sys.exit(f"Error: {path} is not a JSON object. Fix or remove it, then re-run.")
data["kb_app_url"] = os.environ["KB_URL"]
data["kb_api_key_file"] = os.environ["KB_KEY_FILE"]
tmp = path + ".tmp"
with open(tmp, "w", encoding="utf-8") as f:
    json.dump(data, f, indent=2, ensure_ascii=False)
    f.write("\n")
os.replace(tmp, path)
PYEOF
    echo "   Wrote: .claude/kb.json (tier 3 — KB at $KB_URL)"
    if [ -f "$KB_KEY_FILE" ]; then
        # Never pipe an un-inspected HTTP response into sh (CASE-557). Fetch the
        # install script to a temp file, then execute it ONLY on a 2xx status AND
        # a non-empty body — a redirect/error/HTML body (or a Caddy empty-200 on an
        # unmatched path) would otherwise run as shell.
        _kb_install="$(mktemp)"
        _kb_code="$(curl -sSk -o "$_kb_install" -w '%{http_code}' \
            -H "X-API-Key: $(cat "$KB_KEY_FILE")" \
            "${KB_URL%/}/server-api/kb-client/install" 2>/dev/null || echo 000)"
        case "$_kb_code" in
            2??)
                if [ -s "$_kb_install" ] && sh "$_kb_install"; then
                    echo "   Served KB client installed/refreshed (~/.cache/wip-kb-client/)"
                else
                    echo "   WARNING: served-client install returned HTTP $_kb_code but no runnable"
                    echo "            body; run the install one-liner from docs/playbooks/case-workflow.md."
                fi ;;
            *)
                echo "   WARNING: served-client install skipped (HTTP $_kb_code); run the install"
                echo "            one-liner from docs/playbooks/case-workflow.md when KB is reachable." ;;
        esac
        rm -f "$_kb_install"
    else
        echo "   WARNING: KB key file not found at $KB_KEY_FILE; skipped client install."
    fi
    if cp "$WIP_ROOT/docs/slash-commands/backend/wip-case.md" "$WIP_ROOT/.claude/commands/" 2>/dev/null; then
        echo "   Dropped: /wip-case stub"
    fi
}

if $REFRESH_MODE; then
    echo "Refreshing backend agent environment:"
else
    echo "Setting up backend agent:"
fi
echo "  WIP root:  $WIP_ROOT"
echo "  Target:    $TARGET"
[[ -n "$HOST" ]] && echo "  Host:      $HOST"
[[ -n "$CERT_PATH" ]] && echo "  Cert:      $CERT_PATH"
echo ""

# --- Helper: find a compatible Python (3.11-3.13) ---

find_compatible_python() {
    # Prefer specific versions known to work, newest first
    for cmd in python3.13 python3.12 python3.11; do
        local p
        p="$(command -v "$cmd" 2>/dev/null)" || continue
        if [ -n "$p" ]; then
            echo "$p"
            return 0
        fi
    done

    # Fall back to python3 if it's a compatible version
    local p
    p="$(command -v python3 2>/dev/null)" || true
    if [ -n "$p" ]; then
        local ver
        ver="$("$p" -c 'import sys; print(f"{sys.version_info.minor}")' 2>/dev/null)" || true
        if [ -n "$ver" ] && [ "$ver" -ge 11 ] && [ "$ver" -le 13 ]; then
            echo "$p"
            return 0
        fi
    fi

    return 1
}

# --- 1. Set up Python venv (if missing) ---

echo "1. Checking Python venv..."
if [ -d "$WIP_ROOT/.venv" ] && [ -f "$WIP_ROOT/.venv/bin/python" ]; then
    VENV_PYTHON="$WIP_ROOT/.venv/bin/python"
    VENV_VERSION="$("$VENV_PYTHON" --version 2>&1)"
    echo "   Venv exists: $VENV_VERSION"
else
    # Find a compatible Python
    SYSTEM_PYTHON=""
    if SYSTEM_PYTHON="$(find_compatible_python)"; then
        SYSTEM_VERSION="$("$SYSTEM_PYTHON" --version 2>&1)"
        echo "   Using $SYSTEM_VERSION ($SYSTEM_PYTHON)"
    else
        echo ""
        echo "   !!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!"
        echo "   !!  NO COMPATIBLE PYTHON FOUND                        !!"
        echo "   !!                                                     !!"
        echo "   !!  WIP requires Python 3.11, 3.12, or 3.13.          !!"
        echo "   !!  Python 3.14+ is not yet supported.                !!"
        echo "   !!                                                     !!"
        echo "   !!  Install a compatible version:                      !!"
        echo "   !!    macOS:  brew install python@3.13                 !!"
        echo "   !!    Linux:  apt install python3.13 (or similar)      !!"
        echo "   !!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!"
        echo ""
        exit 1
    fi

    echo "   Creating venv..."
    "$SYSTEM_PYTHON" -m venv "$WIP_ROOT/.venv"
    VENV_PYTHON="$WIP_ROOT/.venv/bin/python"

    # shellcheck disable=SC1091
    source "$WIP_ROOT/.venv/bin/activate"

    # Upgrade pip and setuptools — fresh venvs bundle old versions that may not
    # support modern pyproject.toml build backends
    pip install --upgrade pip setuptools -q 2>/dev/null || true

    echo "   Venv created"
fi

# WIP_SKIP_VENV_INSTALL=1: install nothing into the venv below (test tools,
# wip_mcp, WIP-Toolkit + wip-archive). The golden test harness sets it: it
# runs this script in a scratch clone whose .venv is a symlink to the real
# one, and an editable install there records the scratch path in the REAL
# venv — dangling once the scratch clone is deleted. A module that is then
# missing is reported, not installed.
_venv_install_allowed() {
    if [ "${WIP_SKIP_VENV_INSTALL:-}" = "1" ]; then
        echo "   WIP_SKIP_VENV_INSTALL=1 — not installing $1 (missing in venv, or not the pinned version)"
        return 1
    fi
    return 0
}

# Idempotent test-tool install, for the same reason as wip_mcp below: a
# pre-existing .venv skips the create branch above. Without pytest,
# scripts/wip-test.sh fails with "pytest: command not found" well after setup
# reported success — so a failed install here is reported, not swallowed.
# radon and ruff are pinned to CI's versions (.gitea/workflows/test.yaml):
# radon's complexity counts shift across releases, and the pre-commit hook
# enabled below runs the same ratchet CI does; a new ruff release adds findings
# to unchanged lines, which CI's lint then fails. mypy is pinned to the
# version the type gate runs (scripts/check-types.sh, MYPY_VERSION): step 6 of
# scripts/quality-audit.sh refuses a tree checked by another mypy, so the two
# pins have to move together. The check compares the installed versions, so a
# venv holding another ruff, radon or mypy is updated.
RUFF_PIN="0.17.6"
RADON_PIN="6.0.1"
MYPY_PIN="2.4.0"
if ! "$VENV_PYTHON" -c "
import pytest, mypy, build
from importlib.metadata import version
if version('ruff') != '$RUFF_PIN' or version('radon') != '$RADON_PIN' or version('mypy') != '$MYPY_PIN':
    raise SystemExit(1)
" 2>/dev/null \
    && _venv_install_allowed "test tools"; then
    echo "   Installing test tools (pytest, ruff $RUFF_PIN, mypy $MYPY_PIN, build, radon $RADON_PIN)..."
    if "$VENV_PYTHON" -m pip install pytest "ruff==$RUFF_PIN" "mypy==$MYPY_PIN" build "radon==$RADON_PIN" -q 2>&1; then
        echo "   Test tools installed"
    else
        echo ""
        echo "   WARNING: test tool install failed — scripts/wip-test.sh will not run,"
        echo "   and step 4b does not switch on the pre-commit complexity ratchet (it"
        echo "   needs radon; enabling it without radon would refuse every commit). If an"
        echo "   earlier run switched it on, every commit is refused until radon is"
        echo "   installed; step 4b says which of the two it found."
        echo "   Fix manually: .venv/bin/pip install pytest ruff==$RUFF_PIN mypy==$MYPY_PIN build radon==$RADON_PIN"
        echo ""
    fi
fi

# Idempotent wip_mcp install. A pre-existing .venv may be incomplete — a
# spawn-helper that creates .venv before setup runs, or an earlier setup that
# half-failed, leaves the "venv exists" check above satisfied while wip_mcp is
# still missing. The stdio MCP server then dies on import; Claude Code surfaces
# that as "not connected" with no diagnostic.
if ! "$VENV_PYTHON" -c "import wip_mcp" 2>/dev/null && _venv_install_allowed wip_mcp; then
    if [ -f "$WIP_ROOT/components/mcp-server/pyproject.toml" ]; then
        echo "   Installing MCP server dependencies (wip_mcp missing in venv)..."
        if "$VENV_PYTHON" -m pip install -e "$WIP_ROOT/components/mcp-server/" -q 2>&1; then
            echo "   MCP server installed"
        else
            echo ""
            echo "   !!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!"
            echo "   !!  MCP SERVER INSTALL FAILED                          !!"
            echo "   !!                                                     !!"
            echo "   !!  Without this, Claude cannot connect to WIP.        !!"
            echo "   !!  Fix manually:                                      !!"
            echo "   !!    source .venv/bin/activate                        !!"
            echo "   !!    pip install -e components/mcp-server/            !!"
            echo "   !!                                                     !!"
            echo "   !!  Then run /wip-setup in Claude to verify.               !!"
            echo "   !!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!"
            echo ""
        fi
    else
        echo "   WARNING: components/mcp-server/pyproject.toml missing; cannot install wip_mcp"
    fi
fi

# Idempotent WIP-Toolkit install. The toolkit depends on wip-archive, which is
# not on PyPI: it lives in libs/wip-archive, so both are installed in one pip
# call that names the local path. Its declared dependency stays a plain
# version requirement because the toolkit wheel also ships to apps.
if ! "$VENV_PYTHON" -c "import wip_toolkit, wip_archive" 2>/dev/null \
    && _venv_install_allowed "WIP-Toolkit and wip-archive"; then
    if [ -f "$WIP_ROOT/WIP-Toolkit/pyproject.toml" ] && [ -f "$WIP_ROOT/libs/wip-archive/pyproject.toml" ]; then
        echo "   Installing WIP-Toolkit and wip-archive (missing in venv)..."
        if "$VENV_PYTHON" -m pip install -e "$WIP_ROOT/libs/wip-archive" -e "$WIP_ROOT/WIP-Toolkit" -q 2>&1; then
            echo "   WIP-Toolkit installed"
        else
            echo "   WARNING: WIP-Toolkit install failed. Fix manually:"
            echo "     source .venv/bin/activate && pip install -e libs/wip-archive -e WIP-Toolkit"
        fi
    else
        echo "   WARNING: WIP-Toolkit/ or libs/wip-archive/ missing; cannot install the toolkit"
    fi
fi

# --- 2. Generate .mcp.json ---

echo "2. Generating .mcp.json..."

# Determine API key
# The backend agent's MCP server needs a privileged key (wip-admins or wip-services)
# because it operates across namespaces. Non-privileged keys without explicit namespace
# scoping will get no access.
API_KEY=""
API_KEY_FILE=""
API_KEY_SOURCE=""
if [[ "$TARGET" == "local" ]]; then
    # Which install this clone works against (CASE-1225). Several installs
    # can share a host (one per clone, each on its own port), so the clone
    # records its install in .claude/wip-install, and .mcp.json is built
    # from that install's key file and HTTPS port. Resolution, first hit:
    #   0. WIP_INSTALL=<name>               — explicit choice (also re-binds)
    #   1. WIP_API_KEY_FILE_OVERRIDE=<path> — escape hatch, same name and
    #      semantics as create-app-project.sh; the golden harness pins a
    #      canonical path through it, so its output does not depend on the
    #      host's installs. A file that does not exist yet is accepted with
    #      a warning (local mode needs only the PATH).
    #   2. .claude/wip-install              — the clone's existing binding
    #   3. the one running install          — from its registry container's
    #      compose working_dir label (CASE-521), parsed out of the printed
    #      .Labels: podman 6 prints `key=value,…` (CASE-539), podman 5
    #      `map[key:value …]`, and `{{index}}` fails on podman 6's string
    #   4. the only install on the host
    # Anything else (several installs, none bound) is an error naming them:
    # guessing bakes another clone's install into .mcp.json.
    INSTALL_NAME=""
    INSTALL_SOURCE=""
    BINDING_FILE="$WIP_ROOT/.claude/wip-install"
    if [ -n "${WIP_INSTALL:-}" ]; then
        INSTALL_NAME="$WIP_INSTALL"; INSTALL_SOURCE="WIP_INSTALL"
    elif [ -n "${WIP_API_KEY_FILE_OVERRIDE:-}" ]; then
        API_KEY_FILE="$WIP_API_KEY_FILE_OVERRIDE"
        API_KEY_SOURCE="$API_KEY_FILE (WIP_API_KEY_FILE_OVERRIDE)"
        case "$API_KEY_FILE" in
            "$HOME/.wip-deploy/"*/secrets/api-key)
                INSTALL_NAME="${API_KEY_FILE#"$HOME/.wip-deploy/"}"; INSTALL_NAME="${INSTALL_NAME%%/*}" ;;
        esac
        if [ -f "$API_KEY_FILE" ]; then
            API_KEY=$(tr -d '[:space:]' < "$API_KEY_FILE" 2>/dev/null)
        else
            echo "   Warning: $API_KEY_FILE does not exist yet (override accepted as-is)."
        fi
    elif [ -s "$BINDING_FILE" ]; then
        INSTALL_NAME="$(head -1 "$BINDING_FILE" | tr -d '[:space:]')"; INSTALL_SOURCE="$BINDING_FILE"
    else
        _running=""
        if command -v podman >/dev/null 2>&1; then
            # The path is matched in two halves: up to `/.wip-deploy/` nothing but
            # a comma is excluded, because podman 5 separates its map entries with
            # spaces and $HOME may contain one, so an install dir under a home with
            # a space is still found; after `/.wip-deploy/` the install dir ends at
            # the first `,`, space or `]`. Ending there takes the whole basename —
            # --install-dir is not bound by the deployer's `--name` rule, so
            # `wip_old` must not stop at the `_` and read as the install `wip`.
            # Unhandled: a basename containing a space, and an --install-dir
            # outside ~/.wip-deploy.
            # The name comes off with sed, not `xargs basename`, which splits on
            # whitespace and would read a spaced path as two installs.
            # Same parse as create-app-project.sh (Scenario F lockstep).
            _running="$(podman ps --filter label=com.docker.compose.service=registry --format '{{.Labels}}' 2>/dev/null \
                | grep -oE 'com\.docker\.compose\.project\.working_dir[=:][^,]*/\.wip-deploy/[^], ]+' | sed -E 's/^[^=:]*[=:]//' \
                | sed 's#.*/##' | sort -u || true)"
        fi
        _all="$(for _state in "$HOME"/.wip-deploy/*/deployment.deployer-state; do [ -e "$_state" ] && basename "$(dirname "$_state")"; done | sort -u || true)"
        if [ "$(printf '%s\n' "$_running" | grep -c .)" -eq 1 ]; then
            INSTALL_NAME="$_running"; INSTALL_SOURCE="the one running install"
        elif [ -z "$_running" ] && [ "$(printf '%s\n' "$_all" | grep -c .)" -eq 1 ]; then
            INSTALL_NAME="$_all"; INSTALL_SOURCE="the only install on this host"
        elif [ -n "$_all" ]; then
            echo "Error: this host has several WIP installs and this clone is bound to none." >&2
            echo "  Installs: $(printf '%s ' $_all)" >&2
            echo "  Running:  $(printf '%s ' $_running)" >&2
            echo "  Choose the one this clone works against, e.g.:" >&2
            echo "    WIP_INSTALL=<name> $0" >&2
            exit 1
        fi
    fi
    if [ -n "$INSTALL_NAME" ] && [ -z "$API_KEY_FILE" ]; then
        API_KEY_FILE="$HOME/.wip-deploy/$INSTALL_NAME/secrets/api-key"
        API_KEY_SOURCE="$API_KEY_FILE ($INSTALL_SOURCE)"
        if [ ! -f "$API_KEY_FILE" ]; then
            echo "Error: install '$INSTALL_NAME' ($INSTALL_SOURCE) has no key file at $API_KEY_FILE." >&2
            echo "  Is it installed? \`ls ~/.wip-deploy/\` lists the installs; WIP_INSTALL=<name> picks one." >&2
            exit 1
        fi
        API_KEY=$(tr -d '[:space:]' < "$API_KEY_FILE" 2>/dev/null)
    fi
    # Nothing resolved → HARD ERROR. A silent fallback key could not
    # authenticate against any real install — it passed generation only to
    # 401 at connect time.
    if [ -z "$API_KEY_FILE" ]; then
        echo "Error: could not resolve a WIP API key — no WIP install on this host." >&2
        echo "  A generated .mcp.json would look fine and 401 at connect time." >&2
        echo "  Fix (either):" >&2
        echo "    deploy a WIP install first (wip-deploy install ... ), then re-run" >&2
        echo "    or WIP_INSTALL=<name> $0 ... for an install under ~/.wip-deploy/<name>/" >&2
        echo "    or WIP_API_KEY_FILE_OVERRIDE=\$HOME/.wip-deploy/<name>/secrets/api-key $0 ..." >&2
        exit 1
    fi
    # The install's HTTPS port, from its saved spec; 8443 (the default) when
    # the spec cannot be read (an install not created yet).
    HTTPS_PORT=8443
    if [ -n "$INSTALL_NAME" ] && [ -f "$HOME/.wip-deploy/$INSTALL_NAME/deployment.deployer-state" ]; then
        HTTPS_PORT="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["deployment"]["spec"]["network"]["https_port"])' \
            "$HOME/.wip-deploy/$INSTALL_NAME/deployment.deployer-state" 2>/dev/null || echo 8443)"
    fi
    if [ -n "$INSTALL_NAME" ]; then
        mkdir -p "$WIP_ROOT/.claude"
        printf '%s\n' "$INSTALL_NAME" > "$BINDING_FILE"
        echo "   Install: $INSTALL_NAME (from $INSTALL_SOURCE; recorded in .claude/wip-install), https port $HTTPS_PORT"
    fi
    echo "   API key: sourced from $API_KEY_SOURCE (${#API_KEY} chars)"
else
    echo -n "   Enter API key for $HOST (must be wip-admins or wip-services): "
    read -r API_KEY
    if [[ -z "$API_KEY" ]]; then
        echo "   Error: API key is required for remote targets."
        exit 1
    fi
fi

MCP_FLAGS=""
case "$TARGET" in
    local)
        # The engine writes .mcp.json (shared writer with the app scaffold).
        # Always a key FILE: both resolution rungs above yield a wip-deploy
        # secrets file, so rotation applies without re-running this script.
        # (The literal-key variant retired with the silent dev fallback.)
        # Base URL: the bound install's front door on https://localhost:<its
        # https port> (every install's Caddy also answers localhost:<port>);
        # edit after generation for direct-to-service setups.
        MCP_FLAGS="--mcp-python $VENV_PYTHON --mcp-base-url https://localhost:$HTTPS_PORT --mcp-key-file $API_KEY_FILE"
        echo "   .mcp.json: engine surface (stdio, local — $VENV_PYTHON, Caddy-routed on :$HTTPS_PORT)"
        ;;

    ssh)
        echo -n "   SSH user [$USER]: "
        read -r SSH_USER
        SSH_USER="${SSH_USER:-$USER}"

        echo -n "   WIP install path on $HOST [/home/$SSH_USER/World-in-a-Pie]: "
        read -r REMOTE_PATH
        REMOTE_PATH="${REMOTE_PATH:-/home/$SSH_USER/World-in-a-Pie}"

        cat > "$WIP_ROOT/.mcp.json" << EOF
{
  "mcpServers": {
    "wip": {
      "command": "ssh",
      "args": [
        "-o", "StrictHostKeyChecking=no",
        "$SSH_USER@$HOST",
        "cd $REMOTE_PATH && source .venv/bin/activate && REGISTRY_URL=http://localhost:8001 DEF_STORE_URL=http://localhost:8002 TEMPLATE_STORE_URL=http://localhost:8003 DOCUMENT_STORE_URL=http://localhost:8004 REPORTING_SYNC_URL=http://localhost:8005 WIP_API_KEY=$API_KEY python -m wip_mcp.server"
      ]
    }
  }
}
EOF
        echo "   Written: .mcp.json (stdio via SSH to $SSH_USER@$HOST)"
        ;;

    http)
        # Determine URL scheme and port
        URL="https://$HOST/mcp"
        echo "   MCP URL: $URL"

        # Auto-detect TLS cert if not specified
        if [[ -z "$CERT_PATH" ]]; then
            for crt in "$WIP_ROOT/data/secrets/"*.crt; do
                if [[ -f "$crt" ]]; then
                    CERT_PATH="$crt"
                    echo "   Auto-detected cert: $CERT_PATH"
                    break
                fi
            done
        fi

        # Build .mcp.json with optional cert
        if [[ -n "$CERT_PATH" ]]; then
            cat > "$WIP_ROOT/.mcp.json" << EOF
{
  "mcpServers": {
    "wip": {
      "type": "http",
      "url": "$URL",
      "headers": {
        "X-API-Key": "$API_KEY"
      },
      "env": {
        "NODE_EXTRA_CA_CERTS": "$CERT_PATH"
      }
    }
  }
}
EOF
        else
            cat > "$WIP_ROOT/.mcp.json" << EOF
{
  "mcpServers": {
    "wip": {
      "type": "http",
      "url": "$URL",
      "headers": {
        "X-API-Key": "$API_KEY"
      }
    }
  }
}
EOF
        fi
        echo "   Written: .mcp.json (HTTP to $HOST)"
        ;;
esac

# --- 3+4. Content surfaces via the engine (CASE-612 step 3) ---
# CLAUDE.md (render + tier filter), slash commands (wipe + tier gate),
# wake-rollover, settings baseline, and .session-role now run through
# wip_scaffold's surface matrix — one implementation shared with the app
# scaffold, CASE-604 discipline (atomic writes, idempotent, --dry-run).
# Surface policies and CASE provenance live in scaffold/src/wip_scaffold/.

echo "3. Rendering content surfaces (engine)..."
TIER_FLAG=""
if $TIER3; then TIER_FLAG="--tier3"; fi
# shellcheck disable=SC2086  # TIER_FLAG/MCP_FLAGS are deliberately word-split
PYTHONPATH="$WIP_ROOT/scaffold/src${PYTHONPATH:+:$PYTHONPATH}" \
    "$VENV_PYTHON" -m wip_scaffold backend --wip-root "$WIP_ROOT" $TIER_FLAG $MCP_FLAGS
echo "   Written: CLAUDE.md (tier $($TIER3 && echo 3 || echo 2))"

# --- 4b. Git hooks: the pre-commit complexity ratchet ---
# scripts/git-hooks/pre-commit runs the ratchet CI's lint job runs on each
# pushed commit, against the staged snapshot. The ratchet compares commits and
# never reads the working tree, so a bare run before committing checks the
# previous commit and passes, and the new commit fails in CI; running it from a
# hook is what makes it check the commit being made.
#
# Three things keep it from being switched on blindly. radon: the hook needs it
# in .venv and refuses every commit without it, so a run that skipped the
# install above (WIP_SKIP_VENV_INSTALL=1) or saw it fail does not switch it on —
# enabling it there would block every commit for the rest of this clone's life —
# and says so in stronger words when an earlier run already set the key and the
# hook is refusing commits right now. The hook file: nothing to enable if it is
# absent or not executable. And the operator's own hooks: a hooks path someone
# else set is left alone and reported, and so are the hooks sitting in .git/hooks
# that git would run — one of git's hook names, executable, whether a regular
# file or a link to a script elsewhere — because setting core.hooksPath stops git
# looking there at all, which would quietly retire them. A re-run with the key
# already set warns of such hooks added since, which git no longer runs.
if git -C "$WIP_ROOT" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    RATCHET_HOOK="$WIP_ROOT/scripts/git-hooks/pre-commit"
    HOOKS_PATH="$(git -C "$WIP_ROOT" config --get core.hooksPath || true)"
    if ! "$VENV_PYTHON" -c "import radon" >/dev/null 2>&1; then
        if [ "$HOOKS_PATH" = "scripts/git-hooks" ]; then
            # An earlier run set the key; the hook is installed and refuses every
            # commit on a radon-less interpreter, so this is the blocked state,
            # not the disabled one.
            echo "4b. Git hooks: radon is not in .venv, but core.hooksPath is already at"
            echo "    scripts/git-hooks — an earlier run set it, so the complexity ratchet"
            echo "    hook IS active and refuses every commit until radon is back. Install"
            echo "    it with .venv/bin/pip install radon==6.0.1, or turn the hook off with"
            echo "    git config --unset core.hooksPath."
        else
            echo "4b. Git hooks: radon is not in .venv — the complexity ratchet hook is"
            echo "    NOT enabled (enabling it would refuse every commit). Install it with"
            echo "    .venv/bin/pip install radon==6.0.1 and re-run, or set"
            echo "    core.hooksPath yourself; CI's lint job runs the same check anyway."
        fi
    elif [ ! -f "$RATCHET_HOOK" ] || [ ! -x "$RATCHET_HOOK" ]; then
        echo "4b. Git hooks: scripts/git-hooks/pre-commit is missing or not"
        echo "    executable — core.hooksPath left unset."
    else
        # The repository's own hooks directory, not --git-path hooks: that one
        # follows core.hooksPath once it is set, and would list the ratchet
        # hook instead of what sits in .git/hooks.
        GIT_HOOKS_DIR="$(git -C "$WIP_ROOT" rev-parse --git-common-dir)/hooks"
        case "$GIT_HOOKS_DIR" in
            /*) ;;
            *) GIT_HOOKS_DIR="$WIP_ROOT/$GIT_HOOKS_DIR" ;;
        esac
        # -H follows the hooks directory itself when that is a link; -type l
        # catches a hook that links to a script elsewhere, which git runs the
        # same as a file sitting there. Git runs a hook only under one of its own
        # names and only when it is executable, so a backup left next to the real
        # hooks (pre-commit.disabled, commit-msg.bak — mv and cp -p keep the mode
        # bit) or a non-executable file is no hook git would retire. [ -x ]
        # follows a link to its target's mode.
        OWN_HOOKS=""
        while IFS= read -r own; do
            [ -n "$own" ] || continue
            # The names githooks(5) lists as of git 2.47: git runs a file in the
            # hooks directory only under one of them. A hook git introduces later
            # reads as no hook here until the list grows, so keep it in step with
            # the man page.
            case "${own##*/}" in
                applypatch-msg|pre-applypatch|post-applypatch|pre-commit|\
                pre-merge-commit|prepare-commit-msg|commit-msg|post-commit|\
                pre-rebase|post-checkout|post-merge|pre-push|pre-receive|\
                update|proc-receive|post-receive|post-update|\
                reference-transaction|push-to-checkout|pre-auto-gc|\
                post-rewrite|sendemail-validate|fsmonitor-watchman|\
                p4-changelist|p4-prepare-changelist|p4-post-changelist|\
                p4-pre-submit|post-index-change) ;;
                *) continue ;;
            esac
            [ -x "$own" ] && OWN_HOOKS="${OWN_HOOKS:+$OWN_HOOKS
}$own"
        done <<< "$(find -H "$GIT_HOOKS_DIR" -maxdepth 1 \
            \( -type f -o -type l \) ! -name '*.sample' 2>/dev/null | sort || true)"
        if [ -z "$HOOKS_PATH" ] && [ -n "$OWN_HOOKS" ]; then
            echo "4b. Git hooks: $GIT_HOOKS_DIR already holds hooks"
            while IFS= read -r own; do
                [ -n "$own" ] && echo "    runs: ${own##*/}"
            done <<< "$OWN_HOOKS"
            echo "    core.hooksPath left unset — setting it would stop git running"
            echo "    those. To add the complexity ratchet, chain"
            echo "    scripts/git-hooks/pre-commit from them."
        elif [ -z "$HOOKS_PATH" ] || [ "$HOOKS_PATH" = "scripts/git-hooks" ]; then
            git -C "$WIP_ROOT" config core.hooksPath scripts/git-hooks
            echo "4b. Git hooks: pre-commit runs the complexity ratchet (core.hooksPath = scripts/git-hooks)"
            # Set by an earlier run: hooks added to .git/hooks since then are
            # not run, because git looks only at core.hooksPath.
            if [ -n "$OWN_HOOKS" ]; then
                echo "    WARNING: $GIT_HOOKS_DIR holds hooks git does not run while"
                echo "    core.hooksPath points at scripts/git-hooks:"
                while IFS= read -r own; do
                    [ -n "$own" ] && echo "    not run: ${own##*/}"
                done <<< "$OWN_HOOKS"
                echo "    Chain them from scripts/git-hooks, or unset core.hooksPath."
            fi
        else
            echo "4b. Git hooks: core.hooksPath is already '$HOOKS_PATH' — left as is."
            echo "    To run the complexity ratchet before each commit, chain"
            echo "    scripts/git-hooks/pre-commit from that hooks directory."
        fi
    fi
fi

# --- Tier-3 provisioning (CASE-463, CASE-517, CASE-537) ---
# Provisioning (kb.json write, served-client install, /wip-case stub) runs only
# when --kb is passed (KB_OPT_IN) — a tier transition (tier-2→tier-3) or a
# re-affirmed tier-3. A re-sync WITHOUT --kb is offline file-propagation: the
# /wip-case stub is already re-copied above when tier-3, the served client
# self-refreshes on next use (digest-gated), and an existing kb.json must not be
# rewritten (it's user intent, not generated content). Tier-2 runs skip this.
if $KB_OPT_IN; then
    enable_kb
fi

# Session role (CASE-389) + settings baseline (CASE-446: scaffold-owned,
# regenerated every run; settings.local.json never touched — the full
# rationale lives on the surface entries in wip_scaffold/surfaces.py)
# are engine surfaces above.

# --- 5. Verify MCP connectivity (local only) ---

if [[ "$TARGET" == "local" ]]; then
    echo "5. Verifying MCP server can start..."
    # Quick import check — doesn't need services running
    if PYTHONPATH="$WIP_ROOT/components/mcp-server/src" "$WIP_ROOT/.venv/bin/python" -c "import wip_mcp" 2>/dev/null; then
        echo "   MCP server module imports successfully"
    else
        echo "   Warning: MCP server module import failed."
        echo "   Fix: source .venv/bin/activate && pip install -e components/mcp-server/"
    fi
else
    echo "5. Skipping MCP verification (remote target — verify after launching claude)"
fi

# --- Done ---

echo ""
# First command keyed on session STATE, not setup-vs-resync (CASE-532 #1): a
# clone with no .claude/.session-id has never minted a session, so /wip-wake
# would correctly refuse — /wip-setup is the right entry. /wip-wake is only for
# continuing an existing session (after /clear or a compaction reset).
if [ -f "$WIP_ROOT/.claude/.session-id" ]; then
    FIRST_CMD="/wip-wake          # Continue: roll the prior session over + recover context"
else
    FIRST_CMD="/wip-setup         # First run: mint a session ID + load baseline context"
fi
if $REFRESH_MODE; then
    echo "Done! Backend agent environment refreshed."
    echo ""
    echo "Slash-command edits are live in the running session immediately —"
    echo "Claude Code re-reads .claude/commands/ on the next invocation (no /clear"
    echo "or restart). CLAUDE.md and .mcp.json changes do need a next session start."
else
    echo "Done! Backend agent is configured."
fi
echo ""
echo "Next steps:"
echo "  claude"
echo "  $FIRST_CMD"
echo ""
