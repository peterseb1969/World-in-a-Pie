#!/usr/bin/env bash
# Refuses commits that carry per-installation config or secrets.
#
# Three checks on what is staged:
#   1. Paths that only ever hold local config or secrets (.env, .mcp.json,
#      .claude/kb.json, anything under a secrets/ directory, private keys).
#      .gitignore alone does not stop `git add -f` or a file that was tracked
#      before it was ignored.
#   2. The literal value of any secret on this machine: each readable file
#      under ~/.wip-deploy/*/secrets/ (not .DS_Store or *.crt) plus each key
#      file the local config names (*_FILE entries in .env, kb_api_key_file in
#      .claude/kb.json), whose value is 12 characters or longer. Catches a
#      real key pasted anywhere, whatever its shape. A secret file or secrets
#      folder that exists but cannot be read or searched, and an install folder
#      (~/.wip-deploy/<name>) that cannot be searched, is counted: while some
#      secret files can still be read the count is named in a note, and the
#      commit is refused when the host has such paths but none of its secret
#      files could be read. A host with no secret files at all passes this check.
#   3. Shapes of known credentials (Anthropic keys, private-key blocks), and
#      gitleaks when it is installed.
#
# The WIP app scaffold ships this file and enables it on every run when the
# clone has no core.hooksPath of its own. By hand:  git config core.hooksPath .githooks
# Bypass a false positive deliberately:  git commit --no-verify
set -uo pipefail

fail=0
report() { echo "pre-commit: $*" >&2; fail=1; }

# The staged paths, NUL-delimited: a path git would print C-quoted (any
# non-ASCII byte, a '"', a backslash or a control character) arrives as itself.
# Quoted, it matched no pattern below and named no file when handed back to
# git, so all three checks passed it. Read into an array in this shell, not
# a piped loop, which would run in a subshell where `fail` is lost; `read -d
# ''` rather than mapfile, which bash 3.2 (macOS) lacks.
staged=()
while IFS= read -r -d '' f; do staged+=("$f"); done \
  < <(git diff --cached -z --name-only --diff-filter=ACMR)
[ "${#staged[@]}" -eq 0 ] && exit 0

# A path handed back to git as a pathspec is taken literally: a name starting
# with ':' or holding glob characters would otherwise name other files, or none.
staged_diff() { git diff --cached -U0 -- ":(literal)$1"; }

# 1. Forbidden paths
for f in "${staged[@]}"; do
  case "$f" in
    .env.example|*.example) ;;
    .env|.env.*|*/.env|*/.env.*) report "$f is local environment config — keep it untracked" ;;
    .mcp.json|*/.mcp.json) report "$f carries instance URLs and key paths — keep it untracked" ;;
    .claude/kb.json) report "$f is per-installation KB config — commit .claude/kb.json.example instead" ;;
    secrets/*|*/secrets/*) report "$f is under a secrets/ directory" ;;
    *.pem|*.key|*.p12|*.pfx|id_rsa*|id_ed25519*) report "$f looks like a private key or certificate bundle" ;;
  esac
done

# 2. Literal secret values from this machine, collected into $vals: each
# file's content with every CR and LF removed, kept when 12 characters or
# longer (shorter values, and empty files, would match ordinary text).
vals="$(mktemp)"; chmod 600 "$vals"
trap 'rm -f "$vals"' EXIT
key_files=()
# Paths that exist here but this user cannot read: their values cannot be
# collected, so each is counted rather than dropped from the list in silence.
unread=0
add_val_file() {
  local p="$1"
  p="${p/#\~/$HOME}"
  if [ -f "$p" ] && [ -r "$p" ]; then
    key_files+=("$p")
  elif [ -e "$p" ] && [ ! -r "$p" ]; then
    unread=$((unread + 1))
  fi
}
# A folder this user cannot open contributes no file to the glob below: without
# read the names cannot be listed, and without execute a name that was listed
# cannot be stat'd, so `[ -f ]` fails on each. ~/.wip-deploy and each secrets
# folder are listed by a `*` glob, so both read and execute are tested. An
# install folder is only traversed on the way to the fixed name `secrets`, so
# only execute is tested: wip-deploy chmods it 0700, so a folder left by a
# deploy run under another uid is not searchable here and still counts. What
# this stops counting is a mode wip-deploy does not write, such as 0711.
# An unexpanded pattern fails `-d`, so a closed folder counts once, at the
# level where it was found.
for d in "$HOME"/.wip-deploy "$HOME"/.wip-deploy/*/secrets; do
  if [ -d "$d" ] && { [ ! -r "$d" ] || [ ! -x "$d" ]; }; then
    unread=$((unread + 1))
  fi
done
for d in "$HOME"/.wip-deploy/*; do
  if [ -d "$d" ] && [ ! -x "$d" ]; then
    unread=$((unread + 1))
  fi
done
for p in "$HOME"/.wip-deploy/*/secrets/*; do
  case "$p" in *.DS_Store|*.crt) continue ;; esac
  add_val_file "$p"
done
if [ -f .env ]; then
  while IFS= read -r line; do add_val_file "${line#*=}"; done < <(grep -E '^[A-Z0-9_]+_FILE=' .env)
fi
if [ -f .claude/kb.json ]; then
  add_val_file "$(python3 -c 'import json;print(json.load(open(".claude/kb.json")).get("kb_api_key_file",""))' 2>/dev/null)"
fi
# One awk over every file, not a subshell per file: a host with many installs
# holds hundreds of secret files, and forking per file cost over a second on
# every commit. The count guard matters twice: awk with no file reads stdin,
# and bash 3.2 calls an empty "${key_files[@]}" unbound under set -u.
# A line is cut at its first NUL byte. BSD awk (macOS) stops a line there by
# itself; gawk and mawk keep the NUL and the rest inside the value, which then
# never matches a staged line, so a binary secret file went unchecked on Linux.
# Cutting it here makes the value the same on BSD awk, gawk and mawk. BusyBox
# awk ends the line at the NUL and reads the rest as the next line, so there
# the value is the file without its NUL, which does not match the part before.
# A file that can no longer be opened (removed or made unreadable after the
# list was built) is skipped and counted: every awk stops at an operand it
# cannot open, and the values of the files before it were lost with it. Its
# operand is emptied, which POSIX awk skips. When none can be opened, or awk
# fails in any other way, the commit is refused rather than checked against
# nothing or a partial list. The paths counted at the listing above are put
# through the same rule: nothing was checked against them either.
if [ "${#key_files[@]}" -gt 0 ]; then
  awk 'BEGIN { nul = sprintf("%c", 0)
               for (n = 1; n < ARGC; n++)
                 if ((getline probe < ARGV[n]) < 0) { skipped++; ARGV[n] = "" }
                 else { close(ARGV[n]); kept++ }
               # Nothing to check against; with every operand gone awk would
               # also read stdin. A non-zero exit refuses the commit.
               if (!kept) exit 2 }
       function flush() { if (length(v) >= 12) print v; v = "" }
       FNR == 1 && NR > 1 { flush() }
       { if (nul != "" && (i = index($0, nul)) > 0) $0 = substr($0, 1, i - 1)
         gsub(/\r/, ""); v = v $0 }
       END { flush()
             if (skipped) printf "pre-commit: note: %d secret file(s) could not be read and were not checked\n", skipped > "/dev/stderr" }' \
    "${key_files[@]}" >> "$vals" \
    || report "this host's secret files could not be read (none could be opened, or awk failed), so check 2 cannot run"
  if [ "$unread" -gt 0 ]; then
    echo "pre-commit: note: $unread secret file(s) or folder(s) on this host could not be read" \
         "and were not checked" >&2
  fi
elif [ "$unread" -gt 0 ]; then
  # Secret paths exist here and not one of them could be read: check 2 has
  # nothing to read, so the commit is refused rather than passed unchecked.
  report "this host has $unread secret file(s) or folder(s) but none could be" \
         "read, so the commit was not checked against them"
fi

# Checks 2 and 3 read the same added lines: one diff per staged file. Only
# lines inside a hunk count, so the "+++ b/<path>" header is skipped by
# position, not by prefix: an added line that itself starts with "++" shows
# as "+++…" in the diff and is still checked.
added_lines() { staged_diff "$1" | awk '/^@@/ { h = 1; next } h && /^\+/'; }
for f in "${staged[@]}"; do
  added="$(added_lines "$f")"
  if [ -s "$vals" ] && grep -qF -f "$vals" <<< "$added"; then
    report "$f contains the value of a secret from this machine (value not shown)"
  fi

  # 3. Known credential shapes. The gate itself is checked too: neither
  # pattern matches its own text, and an app extends this file.
  if grep -qE 'sk-ant-[A-Za-z0-9_-]{20,}' <<< "$added"; then
    report "$f contains what looks like an Anthropic API key"
  fi
  if grep -qE -- '-----BEGIN [A-Z ]*PRIVATE KEY-----' <<< "$added"; then
    report "$f contains a private key block"
  fi
done

if command -v gitleaks >/dev/null 2>&1; then
  gitleaks protect --staged --redact --no-banner >&2 || report "gitleaks found a likely secret (see above)"
fi

if [ "$fail" -ne 0 ]; then
  echo "pre-commit: commit refused. Unstage the file or remove the value; use --no-verify only for a confirmed false positive." >&2
  exit 1
fi
exit 0
