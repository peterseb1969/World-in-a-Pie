#!/usr/bin/env bash
#
# Smoke test for setup-backend-agent.sh — the "clone → run → assert" path the
# backend scaffold lacked (CASE-537, the sibling of test-create-app-project.sh).
# Exercises the auto-detecting setup command end to end:
#
#   • first setup   — fresh clone (no .mcp.json) → set up, tier 2, /wip-setup guidance
#   • re-sync       — re-run the SAME clone with NO flag → auto-detected "Refreshing",
#                     does not error, guidance flips to /wip-wake once a session exists
#   • tier 3        — scheme-less --kb normalizes to https and writes kb.json (CASE-531),
#                     folding enablement into the one run (no --enable-kb)
#   • kb.json preserved — a re-sync WITHOUT --kb does not rewrite an existing kb.json
#   • removed flags — --refresh / --enable-kb are gone → unknown-option error (CASE-537)
#   • CASE-539 guard — both scaffolds parse the printed podman `.Labels`
#     string the same way (podman 5 map form and podman 6 k=v form), and both
#     still find an install whose directory path contains a space
#
# NOT isolated here: the key-file pin below enters setup-backend-agent.sh's
# install-resolution ladder at its SECOND rung, so nothing CI runs covers the
# rungs around it — 0 an explicit WIP_INSTALL (neutralised by the unset beside the
# pin, so a host that exports one never leaks its install into the fixtures),
# 2 the clone's existing .claude/wip-install binding, 3 the running install read
# from its compose labels (Scenario F runs that label pipeline, but only that),
# 4 the only-install fallback — nor the three refusals the ladder ends in:
# several installs with no binding, a named install with no key file, and no
# install at all. Each of those refuses rather than guesses; reaching them needs a
# host with real installs, which is exactly what a CI runner does not have.
#
# In-situ model: the backend scaffold has NO target-dir arg — it writes into the
# WIP_ROOT it self-locates from its own path. So each scenario runs a COPY of the
# script inside a throwaway fixture WIP_ROOT (mktemp), seeded with the real
# slash-command sources and a stub .venv/bin/python so step 1 short-circuits
# (no real venv build, no network). The developer's real clone is never touched.
#
# Run from the WIP repo root:  ./scripts/tests/test-setup-backend-agent.sh

set -uo pipefail

WIP_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
SRC="$WIP_ROOT/scripts/setup-backend-agent.sh"
export ALLOW_NON_DEVELOP=1

PASS=0
FAIL=0
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

# The key file cannot be detected here: a CI runner has neither podman nor a
# wip-deploy install, and setup-backend-agent.sh refuses without a resolvable
# key. Pin it through the documented escape hatch, as the app smoke test does,
# so this tests the scaffold rather than whatever the host happens to have.
# A developer host CAN defeat that: WIP_INSTALL outranks the override, so on a
# host exporting it every fixture would resolve that install and the pin would be
# silently dead. Poison the name and unset it again — the pair is the test, since
# without the unset every scenario that reaches key resolution fails at
# "Error: install 'smoke-poison' (WIP_INSTALL) has no key file at …"
# instead of quietly reading the host.
# That is A–D: E stops at its unknown-option check, and F never runs the scaffold.
export WIP_INSTALL=smoke-poison
unset WIP_INSTALL
export WIP_API_KEY_FILE_OVERRIDE="$WORK/wip-api-key"
printf 'smoke-key-not-a-real-key\n' > "$WIP_API_KEY_FILE_OVERRIDE"

ok()   { PASS=$((PASS+1)); printf '  ok   %s\n' "$1"; }
bad()  { FAIL=$((FAIL+1)); printf '  FAIL %s\n' "$1"; }
check(){ if eval "$2"; then ok "$1"; else bad "$1"; fi; }

# mk_fixture — build a throwaway WIP_ROOT and echo its path.
mk_fixture() {
    local f; f="$(mktemp -d "$WORK/fixt.XXXXXX")"
    mkdir -p "$f/scripts" "$f/docs/slash-commands/backend" "$f/.claude" "$f/.venv/bin" \
             "$f/scaffold" "$f/agent-scripts"
    cp "$SRC" "$f/scripts/"
    cp "$WIP_ROOT/docs/slash-commands/backend/"*.md "$f/docs/slash-commands/backend/"
    # The surfaces (CLAUDE.md, .mcp.json, commands, settings, scripts) are
    # written by the scaffold engine, which reads its sources from WIP_ROOT.
    cp -R "$WIP_ROOT/scaffold/src" "$WIP_ROOT/scaffold/templates" "$f/scaffold/"
    cp -R "$WIP_ROOT/agent-scripts/src" "$f/agent-scripts/"
    # Stub python: step 1's "venv exists" check short-circuits on --version, and
    # the import checks + step-5 verify just need exit 0 (no real install). The
    # engine call is the one thing that must really run: delegate it to the
    # repo's venv, or no surface is ever written.
    cat > "$f/.venv/bin/python" <<PY
#!/bin/sh
case "\$1" in
  --version) echo "Python 3.13.0 (fixture stub)" ;;
  -m) [ "\$2" = wip_scaffold ] && exec "$WIP_ROOT/.venv/bin/python" "\$@"; exit 0 ;;
  *) exit 0 ;;
esac
PY
    chmod +x "$f/.venv/bin/python"
    echo "$f"
}

run() { # run <fixture> <logfile> <args...> — returns the script's exit code
    local f="$1" log="$2"; shift 2
    "$f/scripts/setup-backend-agent.sh" "$@" >"$log" 2>&1
}

# ── Scenario A: first setup (tier 2) ───────────────────────────────────────
echo "Scenario A — first setup on a fresh clone (tier 2)"
A="$(mk_fixture)"
run "$A" "$WORK/a.log"
check "exit 0"                          "[ $? -eq 0 ]"
check "auto-detected first setup (not Refreshing)" "grep -q 'Setting up backend agent' '$WORK/a.log' && ! grep -q 'Refreshing' '$WORK/a.log'"
check ".mcp.json written"               "[ -f '$A/.mcp.json' ]"
check "CLAUDE.md written"               "[ -f '$A/CLAUDE.md' ]"
check "slash commands copied"           "ls '$A'/.claude/commands/*.md >/dev/null 2>&1"
check ".session-role == BE-YAC"         "[ \"\$(cat '$A/.claude/.session-role')\" = BE-YAC ]"
check "tier 2: no kb.json"              "[ ! -e '$A/.claude/kb.json' ]"
check "tier 2: no /wip-case stub"       "[ ! -e '$A/.claude/commands/wip-case.md' ]"
# Guidance lines are indented commands ("  /wip-setup  # ..."); the anchor
# keeps the engine's "wrote .claude/commands/wip-wake.md" log from matching.
check "guidance points at /wip-setup"   "grep -qE '^ +/wip-setup ' '$WORK/a.log'"
check "guidance NOT /wip-wake (no session yet)" "! grep -qE '^ +/wip-wake ' '$WORK/a.log'"
check ".venv presence alone did NOT trip re-sync" "grep -q 'Setting up backend agent' '$WORK/a.log'"

# ── Scenario B: re-sync auto-detect (no flag, .mcp.json present) ────────────
echo "Scenario B — re-run the SAME clone with no flag → re-sync"
printf 'BE-YAC-20260101-000000\n' > "$A/.claude/.session-id"   # simulate a prior session
run "$A" "$WORK/b.log"
B_RC=$?
check "exit 0 (no refusal)"             "[ $B_RC -eq 0 ] && ! grep -qi 'already' '$WORK/b.log'"
check "auto-detected re-sync (Refreshing)" "grep -q 'Refreshing backend agent environment' '$WORK/b.log'"
check "guidance flips to /wip-wake (session-id present)" "grep -qE '^ +/wip-wake ' '$WORK/b.log'"
check ".mcp.json still present"          "[ -f '$A/.mcp.json' ]"

# ── Scenario C: tier 3 via scheme-less --kb (CASE-531 + folded enablement) ──
echo "Scenario C — first setup with scheme-less --kb (tier 3, CASE-531)"
C="$(mk_fixture)"
printf 'smoke-kb-key-not-a-real-key\n' > "$WORK/kb-key"
run "$C" "$WORK/c.log" --kb 127.0.0.1:9 --kb-key "$WORK/kb-key"
check "exit 0 (unreachable KB is non-fatal)" "[ $? -eq 0 ]"
check "kb.json written (tier 3)"        "[ -f '$C/.claude/kb.json' ]"
check "kb url normalized to https"      "grep -q '\"kb_app_url\": \"https://127.0.0.1:9\"' '$C/.claude/kb.json'"
check "kb.json records the given key file" "grep -q '\"kb_api_key_file\": \"$WORK/kb-key\"' '$C/.claude/kb.json'"
check "/wip-case stub dropped (tier 3)" "[ -f '$C/.claude/commands/wip-case.md' ]"

# ── Scenario C2: --kb without a key file fails; an existing kb.json's key is reused ─
echo "Scenario C2 — --kb needs a key file; a recorded one is reused"
C2="$(mk_fixture)"
run "$C2" "$WORK/c2.log" --kb 127.0.0.1:9
check "no --kb-key, no kb.json: exit non-zero" "[ $? -ne 0 ] && grep -q 'needs --kb-key' '$WORK/c2.log'"
check "no kb.json written"              "[ ! -e '$C2/.claude/kb.json' ]"
run "$C2" "$WORK/c3.log" --kb 127.0.0.1:9 --kb-key "$WORK/missing-key"
check "unreadable key file: exit non-zero" "[ $? -ne 0 ] && grep -q 'not readable' '$WORK/c3.log'"
run "$C" "$WORK/c4.log" --kb 127.0.0.1:9
check "re-run --kb without --kb-key reuses the recorded key" "[ $? -eq 0 ] && grep -q '\"kb_api_key_file\": \"$WORK/kb-key\"' '$C/.claude/kb.json'"

# ── Scenario D: existing kb.json preserved on a re-sync WITHOUT --kb ────────
echo "Scenario D — re-sync without --kb must NOT rewrite kb.json (KB_OPT_IN gate)"
cp "$C/.claude/kb.json" "$WORK/kb-before.json"
run "$C" "$WORK/d.log"
check "exit 0"                          "[ $? -eq 0 ]"
check "kb.json unchanged (not rewritten)" "diff -q '$WORK/kb-before.json' '$C/.claude/kb.json' >/dev/null"

# ── Scenario E: removed mode flags now error (CASE-537) ─────────────────────
echo "Scenario E — --refresh / --enable-kb are gone → unknown-option error"
E="$(mk_fixture)"
run "$E" "$WORK/e1.log" --refresh
check "--refresh rejected (non-zero + Unknown option)" "[ $? -ne 0 ] && grep -q 'Unknown option' '$WORK/e1.log'"
run "$E" "$WORK/e2.log" --enable-kb
check "--enable-kb rejected (non-zero + Unknown option)" "[ $? -ne 0 ] && grep -q 'Unknown option' '$WORK/e2.log'"

# ── Scenario F: CASE-539 lockstep (both scaffolds detect installs the same way) ──
echo "Scenario F — CASE-539 install detection is lockstep across the two scaffolds"
# podman 6.0.0 prints `podman ps` `.Labels` as a comma-joined `key=value`
# string, podman 5 as `map[key:value …]`; `{{index .Labels "…"}}` answers empty
# on the former, which silently defeats the running-install detection. The two
# scaffolds resolve the key file the same way, so a fix landing on one and not
# the other is what this checks — one shared pipeline is not required (the
# backend wants the install NAME, the app the install DIRECTORY), and the
# backend's wraps across continuation lines while the app's stays on one.
fold() { sed -e ':a' -e 'N' -e '$!ba' -e 's/\\\n/ /g' "$1"; }
APP_SRC="$WIP_ROOT/scripts/create-app-project.sh"
# shellcheck disable=SC2034  # read inside the eval'd check strings below
BE_SCAN="$(fold "$SRC" | grep -E "\-\-format '\{\{\.Labels\}\}.*working_dir" || true)"
# shellcheck disable=SC2034  # read inside the eval'd check strings below
APP_SCAN="$(fold "$APP_SRC" | grep -E "\-\-format '\{\{\.Labels\}\}.*working_dir" || true)"
# The shared part: how the printed label string is turned back into paths.
# Beyond it the two legitimately differ — the backend wants the install NAME,
# the app the install DIRECTORY.
# shellcheck disable=SC2034  # read inside the eval'd check strings below
BE_PARSE="$(printf '%s' "$BE_SCAN" | grep -oE "working_dir\[=:\][^|]*\|[[:space:]]*sed -E '[^']*'" || true)"
# shellcheck disable=SC2034  # read inside the eval'd check strings below
APP_PARSE="$(printf '%s' "$APP_SCAN" | grep -oE "working_dir\[=:\][^|]*\|[[:space:]]*sed -E '[^']*'" || true)"

check "the .Labels scan is present in the backend scaffold" "[ -n \"\$BE_SCAN\" ]"
check "the .Labels scan is present in the app scaffold"     "[ -n \"\$APP_SCAN\" ]"
check "backend parses podman 5's map[key:value] form"  "printf '%s' \"\$BE_SCAN\" | grep -q 'working_dir\[=:\]'"
check "app parses podman 5's map[key:value] form"      "printf '%s' \"\$APP_SCAN\" | grep -q 'working_dir\[=:\]'"
check "both scaffolds parse the label string the same way" \
      "[ -n \"\$BE_PARSE\" ] && [ \"\$BE_PARSE\" = \"\$APP_PARSE\" ]"
check "backend's match is scoped to .wip-deploy"  "printf '%s' \"\$BE_SCAN\" | grep -qF '/\.wip-deploy/'"
check "app's match is scoped to .wip-deploy"      "printf '%s' \"\$APP_SCAN\" | grep -qF '/\.wip-deploy/'"
check "backend keeps the CASE-534 '|| true' guard" "printf '%s' \"\$BE_SCAN\" | grep -qF '|| true'"
check "app keeps the CASE-534 '|| true' guard"     "printf '%s' \"\$APP_SCAN\" | grep -qF '|| true'"

# Behaviour, not just text: run each scaffold's own parsing stages — extracted
# from the source, podman call dropped — over synthetic `podman ps` output. The
# label match used to end at the first space, which cut a home directory that
# contains one (`/Users/a b`) down to `/Users/a`: what was left was no longer a
# `.wip-deploy` path, so the install went undetected — fail-closed (the app
# scaffold reaches CASE-558's refusal, the backend falls through to rung 4 and
# refuses "several installs" as soon as the host has one). The checks below need
# both halves of that fix: the match must run past any space in the home part and
# end the install dir at the first `,`, space or `]` after `/.wip-deploy/`, and in
# the backend the name must come off with sed, since `xargs basename` splits its
# input on whitespace and would read one spaced path as two installs.
pipeline_of() { # <folded scaffold line> -> its parsing stages, podman call dropped
    printf '%s' "$1" \
        | sed -E "s@.*--format '\{\{\.Labels\}\}'@@" \
        | sed -E 's@[[:space:]]*\|\|[[:space:]]*true\)"$@@'
}
# shellcheck disable=SC2294  # the argument is a pipeline stage list read out of
# the scaffold source, which is exactly what this runs
run_parse() { # <pipeline text> — synthetic .Labels lines on stdin, as podman prints them
    eval "${1#*\|}"
}
same() { # same <label> <got> <want> — a value comparison, reported like check
    if [ "$2" = "$3" ]; then ok "$1"; else bad "$1 (got '$2', want '$3')"; fi
}
# Two services of one install, printed in both podman's label forms: the app
# scaffold scans every container, the backend only the registry one, and
# sort -u collapses the duplicates either way.
LBL_SPACED='map[com.docker.compose.project.config_files:docker-compose.yaml com.docker.compose.project.working_dir:/Users/a b/.wip-deploy/wip com.docker.compose.service:registry]
com.docker.compose.project.working_dir=/Users/a b/.wip-deploy/wip,com.docker.compose.service=def-store'
LBL_PLAIN='map[com.docker.compose.project.config_files:docker-compose.yaml com.docker.compose.project.working_dir:/home/peter/.wip-deploy/default com.docker.compose.service:registry]
com.docker.compose.project.working_dir=/home/peter/.wip-deploy/default,com.docker.compose.service=def-store'
# An install dir named by --install-dir, which takes any path and so is not bound
# by the deployer's --name rule: `wip_old` is a legal install dir. Ending the
# match on that rule read it as the install `wip`, which is a different install.
LBL_NONNAME='map[com.docker.compose.project.config_files:docker-compose.yaml com.docker.compose.project.working_dir:/home/peter/.wip-deploy/wip_old com.docker.compose.service:registry]
com.docker.compose.project.working_dir=/home/peter/.wip-deploy/wip_old,com.docker.compose.service=def-store'
BE_PIPE="$(pipeline_of "$BE_SCAN")"
APP_PIPE="$(pipeline_of "$APP_SCAN")"
same "app scaffold resolves an install dir whose path has a space" \
     "$(printf '%s\n' "$LBL_SPACED" | run_parse "$APP_PIPE")" "/Users/a b/.wip-deploy/wip"
same "backend scaffold names one install from a spaced install dir" \
     "$(printf '%s\n' "$LBL_SPACED" | run_parse "$BE_PIPE")" "wip"
same "app scaffold still resolves an ordinary install dir" \
     "$(printf '%s\n' "$LBL_PLAIN" | run_parse "$APP_PIPE")" "/home/peter/.wip-deploy/default"
same "backend scaffold still names one ordinary install" \
     "$(printf '%s\n' "$LBL_PLAIN" | run_parse "$BE_PIPE")" "default"
same "app scaffold resolves an install dir the --name rule would not allow" \
     "$(printf '%s\n' "$LBL_NONNAME" | run_parse "$APP_PIPE")" "/home/peter/.wip-deploy/wip_old"
same "backend scaffold names an install dir the --name rule would not allow" \
     "$(printf '%s\n' "$LBL_NONNAME" | run_parse "$BE_PIPE")" "wip_old"

# ── Summary ────────────────────────────────────────────────────────────────
echo ""
echo "setup-backend-agent smoke: $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
