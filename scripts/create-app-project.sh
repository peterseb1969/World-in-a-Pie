#!/usr/bin/env bash
#
# Create a new WIP app project directory with all required files.
#
# Usage (one auto-detecting command — CASE-535):
#   ./scripts/create-app-project.sh /path/to/dir [--kb <url>] [--name "My App"] [--prefix APP-<X>] [--preset query]
#
#   The directory state selects the behavior — you don't pick a mode:
#     • empty/new dir → CREATE: full scaffold + git init (steps 1-8 below).
#     • populated dir → SET UP IN PLACE: refresh everything propagatable from the
#       gene pool without disturbing the app's CLAUDE.md or working tree.
#     • --kb <url>    → TIER 3: fold KB enablement into the same run (no separate
#       step); without it the repo stays tier 2. An existing kb.json keeps its other keys.
#
# Create does:
#   1. Creates the directory structure
#   2. Copies slash commands from docs/slash-commands/app-builder/
#   3. Copies reference docs (Vision.md, AI-Assisted-Development.md, WIP_PoNIFs.md,
#      WIP_DevGuardrails.md, wip-guide.md, technology-stack.md, ui-guidance.md,
#      ontology-support.md, wip-deployable-app-contract.md)
#   4. Generates .mcp.json pointing to this WIP installation
#   5. Copies and extracts client library tarballs + READMEs
#   6. Copies wip-toolkit wheel
#   7. Generates a starter CLAUDE.md
#   8. Initialises a git repo
#
# Set-up-in-place (populated dir) refreshes everything propagatable from the gene
#   pool: slash commands, slash-command playbooks, reference docs, client
#   libraries (tarballs + READMEs), wip-toolkit wheel, and the `wip` server in
#   .mcp.json, set to the current WIP installation path; MCP servers and other
#   keys the app added to .mcp.json are kept, and a .mcp.json that cannot be
#   read or parsed is left as it is, with the scaffold's version written to
#   .mcp.json.refresh. It is idempotent.
#   Does NOT touch: CLAUDE.md (would clobber app-specific customisation — a fresh
#   render is written to CLAUDE.md.refresh unless --force-claude-md),
#   .claude/settings.local.json (never touched), bootstrap templates, or git
#   state. The committed .claude/settings.json is MERGED with the scaffold
#   baseline (CASE-446, CASE-882): baseline entries are added and retired,
#   app-added hooks and permissions are kept, and every change is printed.
#
# The generated .mcp.json uses WIP_API_KEY_FILE instead of a hardcoded key,
# so API key rotation in WIP automatically applies to all apps.

set -euo pipefail

WIP_ROOT="$(cd "$(dirname "$0")/.." && pwd)"

# --- Branch guard (CASE-383) ---
# The scaffold copies gene-pool content (slash commands, docs, templates)
# out of this clone. Running from a non-develop branch (typically a fresh
# clone still on main) seeds the APP-YAC with stale content. Same guard as
# setup-backend-agent.sh.

CURRENT_BRANCH="$(git -C "$WIP_ROOT" rev-parse --abbrev-ref HEAD 2>/dev/null || echo unknown)"
if [[ "$CURRENT_BRANCH" != "develop" && "$CURRENT_BRANCH" != "tutorial" && -z "${ALLOW_NON_DEVELOP:-}" ]]; then
    echo "Error: WIP clone is on '$CURRENT_BRANCH' branch, not 'develop'." >&2
    echo "  Canonical gene-pool content lives on develop." >&2
    echo "  Fix: cd $WIP_ROOT && git checkout develop && git pull" >&2
    echo "  Override (rare): ALLOW_NON_DEVELOP=1 $0 $*" >&2
    exit 1
fi

# --- Parse arguments ---

APP_DIR=""
APP_NAME=""
APP_PREFIX=""
PRESET="standard"
PROFILE="full"
# REFRESH_MODE is AUTO-DETECTED below from the directory state (CASE-535), not
# a user flag: populated dir → set up in place (true); empty/new dir → create.
REFRESH_MODE=false
FORCE_CLAUDE_MD=false
WITH_BOOTSTRAP=false
# Tier-3 (KB) opt-in — CASE-463. Tier 2 (WIP-only) is the default.
KB_URL=""
KB_KEY_FILE=""

while [[ $# -gt 0 ]]; do
    case "$1" in
        --name)
            APP_NAME="$2"
            shift 2
            ;;
        --preset)
            PRESET="$2"
            PRESET_EXPLICIT=1
            shift 2
            ;;
        --prefix)
            APP_PREFIX="$2"
            shift 2
            ;;
        --profile)
            PROFILE="$2"
            PROFILE_EXPLICIT=1
            shift 2
            ;;
        --force-claude-md)
            FORCE_CLAUDE_MD=true
            shift
            ;;
        --with-bootstrap)
            WITH_BOOTSTRAP=true
            shift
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
            echo "Usage: $0 <directory> [--kb <url>] [--name \"App Name\"] [--prefix APP-<X>] [--preset standard|query]"
            echo ""
            echo "Sets up a WIP app project in <directory>. Auto-detects what to do (CASE-535):"
            echo "  • empty/new directory → create a fresh app (git init + full scaffold)"
            echo "  • populated directory → set up the existing checkout in place (idempotent;"
            echo "                          preserves CLAUDE.md and your working tree)"
            echo ""
            echo "There are no separate 'create' / 'refresh' / 'enable-kb' modes to choose —"
            echo "the one intent ('make this checkout a working YAC') is detected from the directory."
            echo ""
            echo "Options:"
            echo "  --kb <url>  Make the repo tier 3 (KB-backed collaboration, CASE-463) — the"
            echo "              explicit tier-3 opt-in. Writes .claude/kb.json, installs the served"
            echo "              KB client, drops the /wip-case stub, registers the role. Scheme is"
            echo "              optional (https:// assumed). Without --kb (and no existing kb.json)"
            echo "              the repo stays tier 2 (WIP-only); an existing kb.json keeps its other keys."
            echo "              Give the KB app's own origin (kb.prod.internal → https://kb.prod.internal),"
            echo "              not WIP's: a URL that redirects breaks the client."
            echo "  --kb-key    Path to the KB API key file issued with this installation. Required"
            echo "              with --kb unless .claude/kb.json already records one; no default."
            echo "  --name      Display name for the app (default: derived from directory name)"
            echo "  --prefix    Session-role prefix (APP-KB, APP-RC, ...). Written to .claude/.session-role"
            echo "              so /wip-setup and /wip-wake mint <PREFIX>-YYYYMMDD-HHMMSS session IDs (CASE-389)."
            echo "  --preset    Project preset: 'standard' (default) or 'query' (NL query app)"
            echo "  --profile   Agent profile: 'full' (default) or 'slim' (short CLAUDE.md, rule cards"
            echo "              instead of depth reading, a script-driven wake — for a local model"
            echo "              with a small working set). Recorded in .claude/.app-meta; a refresh"
            echo "              keeps it unless --profile is given again."
            echo "  --force-claude-md   Overwrite an existing CLAUDE.md outright instead of writing"
            echo "              CLAUDE.md.refresh. App-authored content is lost."
            echo "  --with-bootstrap    Retrofit the genesis bootstrap templates"
            echo "              (templates/bootstrap/*.template) for an app that predates them."
            echo "              Seeds only when templates/bootstrap/ is absent — never resurrects"
            echo "              a dir a built app deleted per the genesis banner. No-op on fresh create"
            echo "              (create always seeds them)."
            echo "  -h          Show this help"
            exit 0
            ;;
        --*)
            # A mistyped/unknown flag must never silently become the target
            # dir — an agent once suggested a nonexistent --refresh, which
            # this branch would have scaffolded into a './--refresh' dir.
            echo "Unknown option: $1"
            echo "Run $0 --help for usage."
            exit 1
            ;;
        *)
            APP_DIR="$1"
            shift
            ;;
    esac
done

if [ -z "$APP_DIR" ]; then
    echo "Error: directory path is required."
    echo "Usage: $0 <directory> [--kb <url>] [--name \"App Name\"] [--prefix APP-<X>] [--preset standard|query]"
    exit 1
fi

if [[ "$PRESET" != "standard" && "$PRESET" != "query" ]]; then
    echo "Error: Unknown preset '$PRESET'. Use 'standard' or 'query'."
    exit 1
fi

if [[ "$PROFILE" != "full" && "$PROFILE" != "slim" ]]; then
    echo "Error: Unknown profile '$PROFILE'. Use 'full' or 'slim'."
    exit 1
fi

# Resolve to absolute path
APP_DIR="$(cd "$(dirname "$APP_DIR")" 2>/dev/null && pwd)/$(basename "$APP_DIR")" || APP_DIR="$(pwd)/$APP_DIR"

# --- Normalize --kb URL scheme (CASE-531) ---
# A scheme-less --kb (e.g. `kb.internal`) makes curl default to http, hit a 308
# redirect, and pipe the redirect HTML into `sh`. Assume https when no scheme.
if [ -n "$KB_URL" ] && [[ "$KB_URL" != *"://"* ]]; then
    KB_URL="https://$KB_URL"
fi

# --- MCP pre-flight: the WIP venv must be able to run wip_mcp (CASE-558) ---
# The generated .mcp.json runs `$WIP_ROOT/.venv/bin/python -m wip_mcp.server`,
# but wip_mcp is provisioned into that venv by setup-backend-agent.sh, not by
# this script. Scaffolding an app against an unprovisioned clone used to emit
# a config that looks fine and dies at connect time (ModuleNotFoundError →
# MCP error -32000). Fail loud here, before anything is generated.
# Deliberately verify-only, no auto-install: the clone's venv belongs to the
# backend scaffold; this script stays out of it (Peter's call, fail loud).
MCP_PYTHON="$WIP_ROOT/.venv/bin/python"
if [ ! -x "$MCP_PYTHON" ]; then
    echo "Error: $MCP_PYTHON not found — this WIP clone has no venv, so the generated .mcp.json could not start the MCP server (error -32000)." >&2
    echo "  Fix: run scripts/setup-backend-agent.sh on this clone first (it creates the venv and installs wip_mcp)." >&2
    exit 1
fi
if ! "$MCP_PYTHON" -c "import wip_mcp" 2>/dev/null; then
    echo "Error: $MCP_PYTHON cannot import wip_mcp — the generated .mcp.json would die at connect time (MCP error -32000)." >&2
    echo "  The clone's venv is provisioned by the backend scaffold, not this script. Fix (either):" >&2
    echo "    cd $WIP_ROOT && .venv/bin/pip install -e components/mcp-server/" >&2
    echo "    or run scripts/setup-backend-agent.sh on this clone" >&2
    exit 1
fi

# --- Auto-detect setup-in-place vs create (CASE-535) ---
# The one user intent ("make this checkout a working YAC") is read from the
# directory, not chosen via a flag: a populated dir is set up in place
# (idempotent; preserves CLAUDE.md + working tree); an empty/new dir is created.
# This is the very check that used to ERROR on a non-empty dir — now it switches.
if [ -d "$APP_DIR" ] && [ -n "$(ls -A "$APP_DIR" 2>/dev/null)" ]; then
    REFRESH_MODE=true
fi

# --- Tier resolution (CASE-463) ---
# Tier 2 (WIP-only) is the default; tier 3 (KB-backed collaboration) is explicit,
# declared by .claude/kb.json. KB_OPT_IN captures the EXPLICIT tier-3 intent —
# `--kb` passed on this run — which is what drives provisioning (a tier
# transition: tier-2→tier-3, or a fresh tier-3 create). TIER3 is the resulting
# tier STATE (kb.json present OR --kb given) and gates emitted content. The tier
# is user intent, not generated content; it deliberately does NOT live in
# settings.json, whose scaffold-owned entries are rewritten every run.
KB_CONFIG="$APP_DIR/.claude/kb.json"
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
    # the repo as it was.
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
    mkdir -p "$APP_DIR/.claude/commands"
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
    # Served-client install: digest-gated, harmless to re-run. Failure is
    # non-fatal — the cached runner may already exist; recovery is the same
    # one-liner by hand (case-workflow playbook, "The served KB client").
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
    if cp "$WIP_ROOT/docs/slash-commands/app-builder/wip-case.md" "$APP_DIR/.claude/commands/" 2>/dev/null; then
        echo "   Dropped: /wip-case stub"
    fi
    # Best-effort: register the role prefix as a SESSION_ROLE term (CASE-420).
    # A tier-3 clone's first /wip-setup session mirror is term-validated against
    # SESSION_ROLE (namespace kb); an unregistered prefix bounces. Enable is
    # exactly when the clone becomes mirror-capable, so it registers here.
    # Non-fatal — a laptop may have no KB reach. APP-KB confirmed SESSION_ROLE
    # still gates the mirror and owns the durable seed; KB_TARGET_YAC is NOT a
    # sync gap (free strings, hand-curated) so it is deliberately skipped.
    # Direct def-store POST is correct: terminology provisioning, not a
    # kb-document write (no CASE-464 gateway conflict). Key from kb.json;
    # bulk-first means HTTP is always 200 — parse the per-item body, not the code.
    # def-store lives on WIP's origin, not the KB's: the KB is an app, served at
    # the root of its own origin https://kb.<WIP hostname>[:port] (the deployer
    # serves every app at <label>.<hostname>, and wip-kb's label is kb), and an
    # app's origin answers /api/def-store with a 302 to the login page. So WIP's
    # origin is kb_app_url without its leading "kb." label. kb_app_url must be the
    # KB's own origin (see --kb); a clone that recorded WIP's origin instead is
    # already broken, because the client install above 404s there.
    ROLE_PREFIX="${APP_PREFIX:-$(cat "$APP_DIR/.claude/.session-role" 2>/dev/null || true)}"
    if [ -n "$ROLE_PREFIX" ] && [ -f "$KB_KEY_FILE" ]; then
        WIP_ORIGIN="$(printf '%s' "${KB_URL%/}" | sed -E 's#^(https?://)kb\.#\1#')"
        DS="$WIP_ORIGIN/api/def-store"
        KB_KEY="$(cat "$KB_KEY_FILE")"
        SR_TID="$(curl -sk "$DS/terminologies/by-value/SESSION_ROLE" -H "X-API-Key: $KB_KEY" 2>/dev/null \
                  | sed -n 's/.*"terminology_id"[": ]*"\([^"]*\)".*/\1/p' | head -1 || true)"
        if [ -z "$SR_TID" ]; then
            echo "   SESSION_ROLE not resolvable at $DS — skip; add $ROLE_PREFIX via APP-KB's SESSION_ROLE.json (CASE-420)"
        else
            SR_RESP="$(curl -sk -X POST "$DS/terminologies/$SR_TID/terms" \
                       -H "X-API-Key: $KB_KEY" -H "Content-Type: application/json" \
                       -d "[{\"value\":\"$ROLE_PREFIX\",\"label\":\"$ROLE_PREFIX\",\"description\":\"YAC role ($ROLE_PREFIX).\"}]" \
                       2>/dev/null || echo '{}')"
            if grep -q '"succeeded":[ ]*1' <<<"$SR_RESP"; then
                echo "   Registered new SESSION_ROLE term: $ROLE_PREFIX"
                echo "   *** Durable seed: add \"$ROLE_PREFIX\" to APP-KB's SESSION_ROLE.json —"
                echo "       live registration alone drifts on the next kb re-bootstrap (CASE-420)."
            elif grep -q 'already exists' <<<"$SR_RESP"; then
                echo "   SESSION_ROLE term $ROLE_PREFIX already present — ok"
            elif [ "$SR_RESP" = '{}' ]; then
                echo "   KB unreachable — register $ROLE_PREFIX in SESSION_ROLE later (re-run with --kb online)"
            else
                echo "   SESSION_ROLE registration: unexpected response for $ROLE_PREFIX — $SR_RESP"
            fi
        fi
    fi
}

# --- Resolve app metadata (CASE-418) ---
# Set-up-in-place NEVER derives metadata from the directory name — that produced
# a namespace of '.' on an in-place run of '.'. Resolution order: persisted
# .claude/.app-meta -> explicit --name -> backfill from the existing
# CLAUDE.md title -> hard error.

APP_META_FILE="$APP_DIR/.claude/.app-meta"
APP_SLUG=""
APP_NAMESPACE=""
META_SOURCE=""

meta_get() { sed -n "s/^$1=\"\(.*\)\"\$/\1/p" "$APP_META_FILE" 2>/dev/null | head -1; }

# The app's namespace from an existing CLAUDE.md: the first backticked token
# under '## Namespace', or under '## Dev Namespace' as apps scaffolded before
# development used the real name still have it. Empty when neither parses.
# Apps keep the namespace they were set up with, whatever its name.
claude_md_namespace() {
    local section
    # shellcheck disable=SC2016  # literal backticks: extracting a `code`-formatted namespace from markdown
    for section in '## Namespace' '## Dev Namespace'; do
        local ns
        ns="$(sed -n "/^${section}\$/,/^## /p" "$APP_DIR/CLAUDE.md" 2>/dev/null | grep -o '`[a-z0-9][a-z0-9_-]*`' | head -1 | tr -d '`' || true)"
        if [ -n "$ns" ]; then
            echo "$ns"
            return
        fi
    done
}

if $REFRESH_MODE; then
    if [ -f "$APP_META_FILE" ] && [ -n "$(meta_get APP_NAME)" ]; then
        APP_NAME="$(meta_get APP_NAME)"
        APP_SLUG="$(meta_get APP_SLUG)"
        # Recorded as DEV_NAMESPACE by scaffolds before the rename.
        APP_NAMESPACE="$(meta_get APP_NAMESPACE)"
        APP_NAMESPACE="${APP_NAMESPACE:-$(meta_get DEV_NAMESPACE)}"
        # The preset resolves like the other recorded fields: --preset wins,
        # else the recorded value, else the default. Without this a plain
        # refresh rewrote a query app's .app-meta to the default preset.
        if [ -z "${PRESET_EXPLICIT:-}" ]; then
            PRESET="$(meta_get PRESET)"
            PRESET="${PRESET:-standard}"
            if [[ "$PRESET" != "standard" && "$PRESET" != "query" ]]; then
                echo "Error: .claude/.app-meta records unknown preset '$PRESET'. Use --preset standard|query."
                exit 1
            fi
        fi
        # The profile resolves the same way: --profile wins, else the
        # recorded value, else full. Without this a plain refresh would put a
        # slim app back on the full profile.
        if [ -z "${PROFILE_EXPLICIT:-}" ]; then
            PROFILE="$(meta_get PROFILE)"
            PROFILE="${PROFILE:-full}"
            if [[ "$PROFILE" != "full" && "$PROFILE" != "slim" ]]; then
                echo "Error: .claude/.app-meta records unknown profile '$PROFILE'. Use --profile full|slim."
                exit 1
            fi
        fi
        META_SOURCE=".claude/.app-meta"
    elif [ -n "$APP_NAME" ]; then
        # An existing app keeps its namespace: recover it from CLAUDE.md
        # rather than defaulting a set-up app onto a different name.
        APP_NAMESPACE="$(claude_md_namespace)"
        META_SOURCE="--name"
    elif [ -f "$APP_DIR/CLAUDE.md" ]; then
        # One-time backfill for pre-.app-meta clones: the title line was
        # interpolated from APP_NAME at create time; the namespace comes from
        # the Namespace (or older Dev Namespace) section.
        APP_NAME="$(sed -n 's/^# //p' "$APP_DIR/CLAUDE.md" | head -1)"
        if [ -z "$APP_NAME" ]; then
            echo "Error: could not derive the app name from $APP_DIR/CLAUDE.md."
            echo "       Re-run with --name \"App Name\"."
            exit 1
        fi
        # Backfill is a fallback parser, not an invariant: a drifted heading
        # leaves it empty, and then it refuses to guess rather than pin a
        # default namespace into durable state.
        APP_NAMESPACE="$(claude_md_namespace)"
        if [ -z "$APP_NAMESPACE" ]; then
            echo "Error: found $APP_DIR/CLAUDE.md but could not parse a"
            echo "       namespace from a '## Namespace' or '## Dev Namespace'"
            echo "       section (the heading may have drifted). Refusing to guess."
            echo "       Fix: write .claude/.app-meta with the real values, or"
            echo "       re-run with --name \"App Name\" (CASE-418/460)."
            exit 1
        fi
        META_SOURCE="CLAUDE.md backfill"
    else
        echo "Error: cannot resolve app metadata for in-place setup: no .claude/.app-meta,"
        echo "       no --name, and no existing CLAUDE.md to derive from."
        echo "       Re-run with --name \"App Name\" (CASE-418)."
        exit 1
    fi
fi

# Derive app name from directory if not provided (create path only — in-place
# setup resolved it above or exited)
if [ -z "$APP_NAME" ]; then
    APP_NAME="$(basename "$APP_DIR" | sed 's/[-_]/ /g' | awk '{for(i=1;i<=NF;i++) $i=toupper(substr($i,1,1)) substr($i,2)}1')"
fi

# Derive slug from app name (lowercase, hyphens) — used for namespace and package name
if [ -z "$APP_SLUG" ]; then
    APP_SLUG="$(echo "$APP_NAME" | tr '[:upper:]' '[:lower:]' | sed 's/ /-/g')"
fi
if [ -z "$APP_NAMESPACE" ]; then
    # Create mode (or a --name refresh with no CLAUDE.md to read): the app's
    # namespace is its slug, the same name on every install, development
    # included. The CLAUDE.md-backfill path never reaches here empty — it
    # fails loud above rather than guess.
    APP_NAMESPACE="${APP_SLUG}"
fi

if $REFRESH_MODE; then
    echo "Refreshing WIP app environment:"
else
    echo "Creating WIP app project:"
fi
echo "  Directory: $APP_DIR"
echo "  App name:  $APP_NAME"
echo "  Slug:      $APP_SLUG"
echo "  Namespace: $APP_NAMESPACE"
if [ -n "$META_SOURCE" ]; then
    echo "  Metadata:  $META_SOURCE"
fi
echo "  Preset:    $PRESET"
echo "  Profile:   $PROFILE"
echo "  WIP root:  $WIP_ROOT"
echo ""

# --- Check prerequisites ---

if $REFRESH_MODE; then
    # Set-up-in-place: the dir is non-empty by construction (that's what selected
    # this path). A missing CLAUDE.md just means it isn't a WIP app yet — warn,
    # don't refuse; we still set it up in place.
    if [ ! -f "$APP_DIR/CLAUDE.md" ]; then
        echo "Warning: $APP_DIR/CLAUDE.md not found — setting up an existing directory in place."
    fi
else
    # Create path: the dir is empty/absent by construction (a non-empty dir would
    # have selected set-up-in-place above — that old error is now the switch).
    if [ ! -d "$WIP_ROOT/docs/slash-commands/app-builder" ]; then
        echo "Error: $WIP_ROOT/docs/slash-commands/app-builder/ not found."
        echo "Run this script from the WIP project root."
        exit 1
    fi
fi

# --- Create directory structure (new projects only) ---

if ! $REFRESH_MODE; then
    echo "1. Creating directory structure..."
    mkdir -p "$APP_DIR/.claude/commands"
    mkdir -p "$APP_DIR/docs"
fi
mkdir -p "$APP_DIR/libs"
mkdir -p "$APP_DIR/tools"

# Slash commands + wake-rollover are engine surfaces (CASE-612 step 3) —
# rendered in one wip_scaffold call further down (after key-file
# resolution, which CLAUDE.md needs). Note the deliberate order change:
# enable_kb below now runs BEFORE the commands copy; its wip-case stub cp
# is belt-only — the engine's tier-gated copy is authoritative either way.

# --- Tier-3 provisioning (CASE-463, CASE-517, CASE-535) ---
# Provisioning (kb.json write, served-client install, SESSION_ROLE POST) runs on
# the explicit tier-3 opt-in only — KB_OPT_IN, i.e. `--kb` passed on this run.
# That covers both a fresh create-with-kb AND retrofitting tier-3 onto a populated
# tier-2 checkout (the old --enable-kb, now folded into the one flow — CASE-532).
# A set-up-in-place run WITHOUT --kb is offline file-propagation: the /wip-case
# stub is already re-copied above, the served client self-refreshes on next use
# (digest-gated), and a pre-existing kb.json must not be rewritten. Tier-2 runs
# (no --kb, no kb.json) skip this entirely.
if $KB_OPT_IN; then
    enable_kb
fi

# Session role (CASE-389), .app-meta (CASE-418), settings baseline
# (CASE-446), post-compact hook (CASE-480), playbooks (copy-only —
# CASE-522), and reference docs are engine surfaces (CASE-612 step 3),
# rendered in the wip_scaffold call further down. Their policies and the
# full per-surface rationale live in scaffold/src/wip_scaffold/surfaces.py.

# --- Bootstrap templates (genesis copies) ---
# The engine's bootstrap-templates surface stamps each copy with source SHA,
# a not-canonical warning, and a delete-after-use instruction. This wrapper
# keeps the WHEN: create always seeds; set-up-in-place seeds ONLY with
# --with-bootstrap AND only when templates/bootstrap/ is absent — a mature
# app that built bootstrap.ts and deleted the dir per the genesis banner
# must NOT have it resurrected, so retrofit is opt-in, never
# automatic-on-absence.
SEED_BOOTSTRAP_FLAG=""
if ! $REFRESH_MODE; then
    SEED_BOOTSTRAP_FLAG="--seed-bootstrap"
elif $WITH_BOOTSTRAP; then
    if [ -d "$APP_DIR/templates/bootstrap" ]; then
        echo "   --with-bootstrap: templates/bootstrap/ already present — left as-is."
        echo "     (A built app that removed it per the genesis banner should not have it"
        echo "      resurrected; delete the dir first if you want fresh genesis copies.)"
    else
        echo "   --with-bootstrap: retrofitting genesis bootstrap templates (app predates them)..."
        SEED_BOOTSTRAP_FLAG="--seed-bootstrap"
    fi
fi

# --- Generate .mcp.json ---

if $REFRESH_MODE; then
    echo "1. Updating the wip server in .mcp.json..."
else
    echo "4. Generating .mcp.json..."
fi

# Determine the API-key secrets file (CASE-520).
# The MCP server reads its key from WIP_API_KEY_FILE at startup, so key rotation
# in wip-deploy automatically propagates without re-running this script. The MCP
# server needs a privileged key (wip-admins or wip-services) because it operates
# across namespaces; app runtime code should use a namespace-scoped key instead.
# This single value flows into .mcp.json, .env, and CLAUDE.md, so resolve it once.
# Resolution priority — avoids the dead-path whack-a-mole of a hardcoded install
# name (CASE-520: a literal 'wip-dev-local' pointed at a nonexistent install, so
# every set-up-in-place re-injected a 401-causing key path):
#   1. WIP_API_KEY_FILE_OVERRIDE — explicit escape hatch.
#   2. set-up-in-place: PRESERVE a readable key file already in the app's .mcp.json
#      (mirrors the WIP_BASE_URL preserve block below — stops set-up-in-place clobbering
#      a known-good path on every run).
#   3. Detect the RUNNING wip-deploy install from a live WIP container's compose
#      working_dir label (the install path itself; container names are
#      service-named, not install-named, so a name guess is unreliable).
#   4. Nothing resolved → HARD ERROR (CASE-558). There is no literal default:
#      the old ~/.wip-deploy/wip-local fallback is a dead path for
#      deploy-guide installs (--name wip), and a stale path written here
#      passes generation only to 401/ENOENT at connect time.
WIP_API_KEY_FILE="${WIP_API_KEY_FILE_OVERRIDE:-}"
if [ -z "$WIP_API_KEY_FILE" ] && $REFRESH_MODE && [ -f "$APP_DIR/.mcp.json" ]; then
    _existing_key="$(python3 -c "import json; print(json.load(open('$APP_DIR/.mcp.json'))['mcpServers']['wip']['env'].get('WIP_API_KEY_FILE',''))" 2>/dev/null || true)"
    if [ -n "$_existing_key" ] && [ -f "$_existing_key" ]; then
        WIP_API_KEY_FILE="$_existing_key"
        echo "   Preserving existing .mcp.json key file: $WIP_API_KEY_FILE"
    fi
fi
if [ -z "$WIP_API_KEY_FILE" ] && command -v podman >/dev/null 2>&1; then
    # `|| true`: grep exits 1 when NO running container is a wip-deploy install.
    # Under `set -euo pipefail` that 1 propagates through the command
    # substitution and kills the script AT THIS ASSIGNMENT — before .mcp.json
    # and .env are ever written (CASE-534). The empty result is handled below.
    # CASE-539: parse working_dir out of the `{{.Labels}}` STRING. podman 6.0.0
    # exposes `podman ps` `.Labels` as a comma-joined string, not a map, so the
    # old `{{index .Labels "…"}}` returned empty for every container — silently
    # defeating the running-install detection. (`podman inspect` is still a map.)
    # podman 5 prints `map[key:value …]` and podman 6 `key=value,…`, so the
    # separator after the key is accepted as either `=` or `:`.
    # The path is matched in two halves. Up to `/.wip-deploy/` only a comma is
    # excluded: podman 5 separates its map entries with spaces, which look exactly
    # like a space inside a path (`/Users/a b`), and the old `[^, ]*` cut such a
    # path short so nothing was detected. After `/.wip-deploy/` the install dir
    # ends at the first `,` (podman 6), space or `]` (podman 5's closing bracket).
    # Ending there takes the whole basename: --install-dir is not bound by the
    # deployer's `--name` rule (`^[a-z][a-z0-9-]*$`, deployer spec
    # DeploymentMetadata.name), and a stop at that rule reads `wip_old` as a
    # different install (`wip`) — see deployer/src/wip_deploy/naming.py.
    # Still not handled: a basename that itself contains a space, and an
    # --install-dir outside ~/.wip-deploy (no `/.wip-deploy/` in the label, so
    # nothing is detected and the refusal below names the escape hatch).
    _wip_dirs="$(podman ps --format '{{.Labels}}' 2>/dev/null | grep -oE 'com\.docker\.compose\.project\.working_dir[=:][^,]*/\.wip-deploy/[^], ]+' | sed -E 's/^[^=:]*[=:]//' | sort -u || true)"
    if [ "$(printf '%s\n' "$_wip_dirs" | grep -c .)" -eq 1 ] && [ -f "$_wip_dirs/secrets/api-key" ]; then
        WIP_API_KEY_FILE="$_wip_dirs/secrets/api-key"
        echo "   Detected running WIP install: $WIP_API_KEY_FILE"
    fi
fi
if [ -z "$WIP_API_KEY_FILE" ]; then
    echo "Error: could not resolve the WIP API key file — no WIP_API_KEY_FILE_OVERRIDE, no preserved .mcp.json path, and no (single) running WIP install detected (CASE-558)." >&2
    echo "  Fix (either):" >&2
    echo "    deploy a WIP install first (wip-deploy install ... --name wip), then re-run" >&2
    echo "    or WIP_API_KEY_FILE_OVERRIDE=\$HOME/.wip-deploy/<name>/secrets/api-key $0 ..." >&2
    exit 1
fi
if [ ! -f "$WIP_API_KEY_FILE" ]; then
    # Only reachable via WIP_API_KEY_FILE_OVERRIDE — the preserve and
    # auto-detect steps both check existence. Keep the explicit escape
    # hatch usable for pre-provisioning, but say so.
    echo "   Warning: $WIP_API_KEY_FILE does not exist yet (override accepted as-is)."
fi

# Python path: the MCP pre-flight (CASE-558) already guaranteed this
# interpreter exists and imports wip_mcp. No system-python fallback — a
# python without wip_mcp is exactly the -32000 the pre-flight exists to stop.
PYTHON_PATH="$MCP_PYTHON"

# Target base URL for the WIP services (CASE-516). Default is the local Caddy.
# On set-up-in-place, PRESERVE a deliberate non-localhost target already in .mcp.json
# instead of clobbering it back to localhost — an earlier refresh silently reset
# APP-KB's hand-set kb.internal target. Override with WIP_BASE_URL_OVERRIDE.
WIP_BASE_URL="${WIP_BASE_URL_OVERRIDE:-}"
if [ -z "$WIP_BASE_URL" ] && $REFRESH_MODE && [ -f "$APP_DIR/.mcp.json" ]; then
    WIP_BASE_URL="$(python3 -c "import json; print(json.load(open('$APP_DIR/.mcp.json'))['mcpServers']['wip']['env'].get('REGISTRY_URL',''))" 2>/dev/null || true)"
    [ -n "$WIP_BASE_URL" ] && echo "   Preserving existing .mcp.json target: $WIP_BASE_URL"
fi
WIP_BASE_URL="${WIP_BASE_URL:-https://localhost:8443}"

# .mcp.json is an engine surface (shared writer with the backend scaffold —
# the two heredocs were drifting independently). Written by the wip_scaffold
# call further down via the --mcp-* flags.
echo "   .mcp.json: engine surface (key source: $WIP_API_KEY_FILE)"

# .env's runtime key: the app's own key once the app is part of the install.
# `wip-deploy add-app` writes it beside the master key as
# app-<manifest name>-api-key; the scaffold looks for app-<slug>-api-key, so
# a manifest named differently from the slug reads as "not found" and is
# named below. .mcp.json and CLAUDE.md keep the master key: the development
# MCP server works across namespaces. On a re-run the engine repoints an
# existing .env only when it still names this master key.
APP_KEY_FILE="$(dirname "$WIP_API_KEY_FILE")/app-$APP_SLUG-api-key"
if [ -r "$APP_KEY_FILE" ]; then
    ENV_KEY_FILE="$APP_KEY_FILE"
    echo "   .env key: the app's own key ($APP_KEY_FILE)"
else
    ENV_KEY_FILE="$WIP_API_KEY_FILE"
    echo "   .env key: the master key — no app key at $APP_KEY_FILE yet; after"
    echo "     'wip-deploy add-app' (the key is app-<manifest name>-api-key), re-run to switch."
fi

# --- Build the libraries apps vendor ---
#
# The three npm tarballs (@wip/client, @wip/react, @wip/proxy) and the two
# wheels (wip-archive, wip-toolkit) are built fresh on every run — the one
# exception being a test session that names its own build directory through
# WIP_LIB_BUILD_CACHE, which reuses the builds it made earlier in that session
# (see scripts/lib_artifacts.py) — under versions computed from git
# (scripts/lib_artifacts.py): a package's version moves exactly when its
# directory changes, so one file name never names two contents (npm's lockfile
# hash and pip's installed-version check both depend on that). Outside that
# exception, nothing is selected from leftovers, and nothing is skipped: a
# library that cannot be built stops the run before the app is touched, on
# create and refresh alike.
if $REFRESH_MODE; then
    echo "2. Building client libraries and wheels..."
else
    echo "5. Building client libraries and wheels..."
fi

# Python for the wheel builds — prefer WIP's venv (has `build` installed)
if [ -f "$WIP_ROOT/.venv/bin/python" ]; then
    TOOLKIT_PYTHON="$WIP_ROOT/.venv/bin/python"
else
    TOOLKIT_PYTHON="$(command -v python3 || true)"
fi
if [ -z "$TOOLKIT_PYTHON" ] || ! command -v npm &>/dev/null; then
    echo "   ERROR: building the libraries needs npm and a Python with 'build' installed."
    echo "   Nothing in the app was changed. Install them, then re-run this script."
    exit 1
fi
LIB_OUT="$(mktemp -d)"
LOCK_STAGE=""
trap 'rm -rf "$LIB_OUT" ${LOCK_STAGE:+"$LOCK_STAGE"}' EXIT
if ! LIB_PATHS="$("$TOOLKIT_PYTHON" "$WIP_ROOT/scripts/lib_artifacts.py" build --out "$LIB_OUT")"; then
    echo "   ERROR: a library could not be built (the error is above)."
    echo "   Nothing in the app was changed. Fix it, then re-run this script."
    exit 1
fi
lib_path() { printf '%s\n' "$LIB_PATHS" | sed -n "s/^$1=//p"; }
CLIENT_TARBALL="$(lib_path wip-client)"
REACT_TARBALL="$(lib_path wip-react)"
PROXY_TARBALL="$(lib_path wip-proxy)"
TOOLKIT_WHEEL="$(lib_path wip-toolkit)"
ARCHIVE_WHEEL="$(lib_path wip-archive)"
for _built in "$CLIENT_TARBALL" "$REACT_TARBALL" "$PROXY_TARBALL" "$TOOLKIT_WHEEL" "$ARCHIVE_WHEEL"; do
    echo "   Built $(basename "$_built")"
done
LIB_FLAGS="--lib-client $CLIENT_TARBALL --lib-react $REACT_TARBALL --lib-proxy $PROXY_TARBALL"
TOOLKIT_FLAG="--toolkit-wheel $TOOLKIT_WHEEL"
ARCHIVE_FLAG="--archive-wheel $ARCHIVE_WHEEL"

# --- Query scaffold (--preset query only, new projects only) ---
# Engine surfaces: a curated copy (package-lock.json and strays deliberately
# excluded) with in-process placeholder substitution — the sed -i calls that
# made this script macOS-only are gone. The wrapper keeps the create+preset
# gate; the .env.example namespace value is substituted during the copy.
QUERY_FLAG=""
if ! $REFRESH_MODE && [ "$PRESET" = "query" ]; then
    if [ ! -d "$WIP_ROOT/scripts/scaffold-query" ]; then
        echo "Error: Scaffold template directory not found: $WIP_ROOT/scripts/scaffold-query"
        exit 1
    fi
    echo "7. NL query scaffold: engine surface (slug: $APP_SLUG)"
    QUERY_FLAG="--query-scaffold"
    STEP_OFFSET=1
else
    STEP_OFFSET=0
fi

# --- The app's namespace ---
# Not created here. The app's reservation on the install plus its bootstrap
# create it, or the developer does while modelling; the scaffold never writes
# to the live install with the master key.

if ! $REFRESH_MODE; then
    # (.env.example's WIP_NAMESPACE is substituted by the engine's
    # query-scaffold surface during the copy — no post-hoc sed.)

    # .env is an engine surface (create-time only — this block only runs on
    # create): points the runtime at the live secrets FILE, never a baked
    # plaintext key, so rotation is a restart instead of a stranded fleet.
    STEP_NUM=$((7 + STEP_OFFSET))
    echo "$STEP_NUM. Pointing .env runtime key at $ENV_KEY_FILE (engine surface)..."
    STEP_OFFSET=$((STEP_OFFSET + 1))
    WRITE_ENV_FLAG="--write-env"
fi
# Fresh-checkout self-heal, same class as .session-role: .env is gitignored,
# so a fresh clone never has it and /wip-setup's key checks dead-end. Its
# content is entirely machine-derived (a key-file pointer, nothing
# app-authored), so a refresh recreates it when ABSENT — but never touches
# an existing one, which may carry an operator's least-privilege key path.
if $REFRESH_MODE && [ ! -f "$APP_DIR/.env" ]; then
    echo "   .env absent (fresh checkout) — recreating the key-file pointer (engine surface)..."
    WRITE_ENV_FLAG="--write-env"
fi
WRITE_ENV_FLAG="${WRITE_ENV_FLAG:-}"

# --- Content surfaces via the engine (CASE-612 step 3) ---
# Slash commands (wipe + tier gate), wake-rollover, .session-role,
# .app-meta, settings baseline, post-compact hook, playbooks (copy-only —
# CASE-522), reference docs, and CLAUDE.md (create → CLAUDE.md; refresh +
# existing → CLAUDE.md.refresh unless --force-claude-md, CASE-418) run
# through wip_scaffold's surface matrix — one implementation shared with
# the backend scaffold, CASE-604 discipline (atomic writes, idempotent,
# --dry-run). .mcp.json, the libraries and toolkit, the bootstrap
# templates, the query preset and .env are engine surfaces too, fed by the
# flags below. Placed here because the CLAUDE.md render needs the resolved
# WIP_API_KEY_FILE. bash retains: guards, arg parsing, enable_kb, namespace
# resolution, the library builds, git init, and deciding when each engine
# flag is passed.
if ! $REFRESH_MODE; then
STEP_NUM=$((7 + STEP_OFFSET))
echo "$STEP_NUM. Rendering content surfaces (engine)..."
else
echo "Rendering content surfaces (engine; metadata: $META_SOURCE)..."
fi
# Fresh-checkout self-heal: .session-role is gitignored, so a brand-new
# clone never has it — but the committed .app-meta records ROLE_PREFIX
# (written by the engine on every run). Precedence: --prefix > existing
# local file > .app-meta. Without this, a fresh checkout dead-ends at
# /wip-setup's identity pre-flight until someone re-runs with --prefix.
if [ -z "$APP_PREFIX" ] && [ ! -f "$APP_DIR/.claude/.session-role" ]; then
    APP_PREFIX="$(meta_get ROLE_PREFIX || true)"
    [ -n "$APP_PREFIX" ] && echo "   Role prefix restored from .app-meta: $APP_PREFIX"
fi

# Lockfile sync (refresh only), staged. Copying a tarball alone leaves
# package-lock.json pinning the OLD content hash and `npm ci` (the
# Dockerfile default) fails with EINTEGRITY; `npm install ./libs/<tgz>`
# rewrites the `file:` spec and re-hashes from disk. npm is an ACTION, so it
# runs here — but on a temp copy of package.json + package-lock.json beside
# the new tarballs, never on the app. The engine's lockfile surface then
# checks the result and writes it in the same all-or-nothing apply as the
# tarballs, so a failed sync stops the run with the app untouched. Only deps
# the app already declares are synced.
LOCK_STAGE=""
LOCK_FLAG=""
if $REFRESH_MODE && [ -f "$APP_DIR/package.json" ]; then
    SYNC_SPECS=()
    for tb in "$CLIENT_TARBALL" "$REACT_TARBALL" "$PROXY_TARBALL"; do
        [ -n "$tb" ] || continue
        pkg="@wip/$(basename "$tb" | sed 's/^wip-//; s/-[0-9].*//')"
        if grep -q "\"$pkg\"" "$APP_DIR/package.json"; then
            SYNC_SPECS+=("./libs/$(basename "$tb")")
        fi
    done
    if [ ${#SYNC_SPECS[@]} -gt 0 ]; then
        if ! command -v npm &>/dev/null; then
            echo "   ERROR: the app depends on @wip libraries, but npm is not on PATH, so"
            echo "   package.json and package-lock.json cannot be synced to the new tarballs."
            echo "   Nothing in the app was changed. Install npm, then re-run this script."
            exit 1
        fi
        LOCK_STAGE="$(mktemp -d)"
        mkdir "$LOCK_STAGE/libs"
        cp "$APP_DIR/package.json" "$LOCK_STAGE/"
        for f in package-lock.json .npmrc; do
            if [ -f "$APP_DIR/$f" ]; then cp "$APP_DIR/$f" "$LOCK_STAGE/"; fi
        done
        for tb in "$CLIENT_TARBALL" "$REACT_TARBALL" "$PROXY_TARBALL"; do
            if [ -n "$tb" ]; then cp "$tb" "$LOCK_STAGE/libs/"; fi
        done
        echo "   Syncing package.json + package-lock.json to the shipped tarballs (staged)..."
        if ! (cd "$LOCK_STAGE" && npm install --package-lock-only "${SYNC_SPECS[@]}" \
                --no-audit --no-fund --loglevel=error); then
            echo "   ERROR: npm could not sync the lockfile. Nothing in the app was changed."
            echo "   Fix the npm error above, then re-run this script."
            exit 1
        fi
        LOCK_FLAG="--lockfile-from $LOCK_STAGE"
    fi
fi

ENGINE_FLAGS=""
if $TIER3; then ENGINE_FLAGS="$ENGINE_FLAGS --tier3"; fi
if $REFRESH_MODE; then ENGINE_FLAGS="$ENGINE_FLAGS --refresh"; fi
if $FORCE_CLAUDE_MD; then ENGINE_FLAGS="$ENGINE_FLAGS --force-claude-md"; fi
# The engine keeps an .mcp.json it cannot read or parse and writes its own
# version to .mcp.json.refresh. Every write it makes is an atomic replace,
# which gives the file a new inode, so an unchanged inode means it was kept.
# An absent file prints nothing; `|| true` keeps pipefail from ending the
# script there.
mcp_inode() { { ls -i "$APP_DIR/.mcp.json" 2>/dev/null || true; } | awk '{print $1}'; }
MCP_INODE_BEFORE="$(mcp_inode)"
# shellcheck disable=SC2086  # ENGINE_FLAGS is deliberately word-split (0..3 flags)
PYTHONPATH="$WIP_ROOT/scaffold/src${PYTHONPATH:+:$PYTHONPATH}" \
    "$MCP_PYTHON" -m wip_scaffold app \
    --wip-root "$WIP_ROOT" --app-dir "$APP_DIR" \
    --app-name "$APP_NAME" --app-slug "$APP_SLUG" \
    --namespace "$APP_NAMESPACE" --key-file "$WIP_API_KEY_FILE" \
    --preset "$PRESET" --profile "$PROFILE" --role-prefix "$APP_PREFIX" \
    --mcp-python "$PYTHON_PATH" --mcp-base-url "$WIP_BASE_URL" \
    --mcp-key-file "$WIP_API_KEY_FILE" \
    --env-key-file "$ENV_KEY_FILE" \
    $LIB_FLAGS $LOCK_FLAG $TOOLKIT_FLAG $ARCHIVE_FLAG $QUERY_FLAG $SEED_BOOTSTRAP_FLAG $WRITE_ENV_FLAG $ENGINE_FLAGS
MCP_KEPT=false
if [ -n "$MCP_INODE_BEFORE" ] && [ "$(mcp_inode)" = "$MCP_INODE_BEFORE" ]; then
    MCP_KEPT=true
fi

# Host node_modules (refresh only, best effort). package.json and the
# lockfile were already re-pointed by the engine's lockfile surface, so the
# app is consistent whether or not this runs; it only keeps an existing
# local install current for tooling run outside the container.
if [ -n "$LOCK_STAGE" ]; then
    echo "   Lockfile synced — commit package.json + package-lock.json in the app repo."
    if [ -d "$APP_DIR/node_modules" ]; then
        if ! (cd "$APP_DIR" && npm install --no-audit --no-fund --loglevel=error); then
            echo "   WARNING: npm install failed — the app's files are consistent; refresh the"
            echo "            local install by hand: cd $APP_DIR && npm install"
        fi
    fi
fi

# --- Gitignore sentinels (every run) ---
# Per-machine and per-installation files never belong in git:
# - .env and .mcp.json (and the .mcp.json.refresh sidecar a refresh writes
#   beside an .mcp.json it cannot merge) carry instance URLs and key-file paths. Before key
#   files existed, both carried literal WIP API keys, and the first
#   `git add -A` below committed them into app repos.
# - .claude/kb.json names this installation's KB and its key file.
#   .claude/kb.json.example is the tracked template.
# - .session-id is per session, .session-role is regenerated by --prefix or
#   a re-run, and settings.local.json is operator-owned.
# Every run adds missing entries, so existing apps catch up on refresh.
for _ign in '.env' '.mcp.json' '.mcp.json.refresh' '.claude/kb.json' \
            '.claude/.session-id' '.claude/.session-role' '.claude/settings.local.json'; do
    if [ ! -f "$APP_DIR/.gitignore" ]; then
        printf '%s\n' "$_ign" > "$APP_DIR/.gitignore"
    elif ! grep -qx "$_ign" "$APP_DIR/.gitignore"; then
        printf '%s\n' "$_ign" >> "$APP_DIR/.gitignore"
    fi
done

# An ignore entry does not untrack a file that is already committed. Name
# the fix and leave it to the owner: the scaffold never commits on refresh.
if $REFRESH_MODE && [ -d "$APP_DIR/.git" ]; then
    _tracked="$(git -C "$APP_DIR" ls-files -- .env .mcp.json .claude/kb.json 2>/dev/null || true)"
    if [ -n "$_tracked" ]; then
        # One line: ls-files prints a path per line (fixed, space-free names).
        _tracked="${_tracked//$'\n'/ }"
        echo "   WARNING: local config is tracked in git: $_tracked"
        echo "            Untrack it (the files stay on disk), then commit:"
        echo "              git -C \"$APP_DIR\" rm --cached $_tracked"
    fi
fi

# Enable the hooks shipped in .githooks/: the pre-commit gate and the
# post-commit commits.md logger. A clone that already points core.hooksPath
# somewhere (husky, a team hook dir) keeps it, and gets neither.
_enable_hooks() {
    if [ -f "$APP_DIR/.githooks/pre-commit" ] \
        && [ -z "$(git -C "$APP_DIR" config --local core.hooksPath 2>/dev/null)" ]; then
        git -C "$APP_DIR" config --local core.hooksPath .githooks
        echo "   Enabled the commit hooks (core.hooksPath=.githooks)"
    fi
}
if $REFRESH_MODE && [ -d "$APP_DIR/.git" ]; then
    _enable_hooks
fi

if ! $REFRESH_MODE; then
# --- Initialise git ---

STEP_NUM=$((8 + STEP_OFFSET))
echo "$STEP_NUM. Initialising git repository..."
# The gate is enabled before the first commit: that commit is the one that
# carried local config into app repos before these sentinels existed.
git -C "$APP_DIR" init -q
_enable_hooks
(cd "$APP_DIR" && git add -A && git commit -q -m "Initial project setup for $APP_NAME

Generated by WIP create-app-project.sh from:
  $WIP_ROOT")
echo "   Git repo initialised with initial commit"
fi  # end of ! $REFRESH_MODE block (git init)

# --- Done ---

echo ""
if $REFRESH_MODE; then
    echo "Done! Environment refreshed at: $APP_DIR"
else
    echo "Done! Your app project is ready at: $APP_DIR"
fi
echo ""

# First command keyed on session STATE, not create-vs-setup (CASE-532 #1): a
# freshly-set-up checkout has no .claude/.session-id, so /wip-wake would
# correctly refuse — /wip-setup is the right entry. /wip-wake is only for
# continuing an existing session (after /clear or a compaction reset).
if [ -f "$APP_DIR/.claude/.session-id" ]; then
    FIRST_CMD="/wip-wake     # Continue: roll the prior session over + recover context"
else
    FIRST_CMD="/wip-setup    # First run: mint a session ID + load baseline context"
fi

echo "Next steps:"
echo "  cd $APP_DIR"
echo "  claude          # Launch Claude Code"
echo "  $FIRST_CMD"
if ! $REFRESH_MODE; then
    echo "  /wip-explore    # Then start Phase 1 (explore the domain)"
fi
echo ""
echo "Verify MCP connection:"
echo "  In Claude Code, run /mcp — you should see 108 tools and 5 resources."
if $REFRESH_MODE; then
    echo ""
    if $MCP_KEPT; then
        echo "Note: .mcp.json was kept as it was: the scaffold could not read or parse it"
        echo "      (the NOTICE above says why). This machine's version is in .mcp.json.refresh."
        echo "      Fix .mcp.json from it, delete the sidecar, then re-run."
    else
        echo "Note: the wip server in .mcp.json has been regenerated with paths for this machine; any other servers or keys in it were kept."
    fi
fi
