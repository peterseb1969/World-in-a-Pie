---
description: Cross-agent case management — file/list/read/respond/comment/close/implement bugs and requests for other YACs.
---

Cross-agent case workflow (tier 3). Subcommands: `file`, `list`, `read`, `respond`, `comment`, `close`, `implement`, `reopen`.

This stub is deliberately thin: it carries only the tier
check, the cache-ensure, the cheap read paths, and two write-flow steps. Every
verb procedure, gateway endpoint, and format rule lives in the SERVED playbook
(`~/.cache/wip-kb-client/case-workflow.md`), which version-matches the
backend by construction — do not reproduce its content here. Those two steps
are the deliberate exceptions: the claim step (write verbs, step 0) and the
attribution line (step 1) both apply at the moment of acting, so they are
stated here as well as in the playbook. Change either one in every copy — the
served bundle, this stub, and the repo's playbook copy
(`docs/playbooks/case-workflow.md`).

**Pre-flight (do this first, every time):**

1. **Tier check** — `test -f .claude/kb.json`. If missing, tell Peter: "This is a tier-2 repo — cross-agent cases are not enabled. Enable with the scaffold's `--enable-kb`." Then STOP.
2. **Cache-ensure** — `test -f ~/.cache/wip-kb-client/kb-client.sh && command -v kbc >/dev/null`. Both halves matter: every verb below invokes the on-PATH `kbc` shim, which is a separate file from the cached runner and is not self-healed by a flow that never reaches the runner. If either is missing, install the served client using the two facts in `.claude/kb.json`:
   ```bash
   curl -fsSk -H "X-API-Key: $(cat "$(python3 -c 'import json;print(json.load(open(".claude/kb.json"))["kb_api_key_file"])')")" \
     "$(python3 -c 'import json;print(json.load(open(".claude/kb.json"))["kb_app_url"])')/server-api/kb-client/install" | sh
   ```
   If `kbc` still does not resolve after the install (`~/.local/bin` absent from PATH), invoke the runner directly — `bash ~/.cache/wip-kb-client/kb-client.sh <script> …` is the equivalent form; do not loop the install.

**`read` short-circuit:**

If `$ARGUMENTS` starts with `read ` followed by a case number — optionally followed by read selectors and/or `--brief`:

1. Run `case-fetch.py case <N>`, **forwarding any read selectors the user passed** (do NOT silently drop them — that returns the case body when the user asked for a response). Do NOT treat the flag list below as the source of truth: the served playbook's `/wip-case read` section (`~/.cache/wip-kb-client/case-workflow.md`) is authoritative and version-matched to the instance — consult it for any selector you don't recognize, so new read forms work with zero stub change. Forward real `--flags` verbatim; map a bare shortcut to its flag per the playbook's documented forms. Current forms: bare `read <n>` → `case <n>` (default `view=both` = body + full thread, no playbook load needed); `read <n> responses` → `--view responses`; `read <n> case` → `--view case`; `read <n> latest` → `--response latest`; `read <n> <seq>` → `--response <seq>`; `--format json` for the raw payload. `--brief` is a STUB-only flag (skip the assessment in step 3) — strip it before building the case-fetch command.

   ```bash
   kbc case-fetch.py case <N> [selectors…]
   ```
2. Present the fetched case to the user.
3. **If `--brief` was passed:** STOP here (raw read only). Otherwise continue to the assessment (the default).
4. **Assess the case** and append the structured block below. Actually look — read the files/code the case cites, and check whether sibling `related:` cases are still open — before writing each line. Do NOT assess from the case prose alone.

   ```
   ## CASE-<N> — assessment
   - Relevance: live | stale (cites X that no longer exists) | superseded by CASE-Y | overtaken by code (detail)
   - Accuracy: verified against <files/commands you actually read or ran> | UNCHECKED: <load-bearing claims you did NOT verify> → deeper verify before implementing? [yes/no]
   - Effort: S | M | L — touches <surfaces you inspected>; depends on <prereq cases / blockers>
   - Recommendation: <one line — act now / needs verification / stale-consider-closing / blocked on X>
   ```

   Assessment rules (the point of the feature — follow them or the block is worse than useless):
   - **Accuracy is two-part and honest.** State only what you actually verified, and against what (`path:line`, a command you ran, a doc you read). List every load-bearing claim you did NOT check under `UNCHECKED:`. Read-time checks are shallow — if a load-bearing claim is unverified, set "deeper verify before implementing? yes". Never write "verified" for something inferred from the case text.
   - **Cross-repo honesty.** If the case targets code not in your repo, say so under `UNCHECKED:` ("targets code not present in this clone") — do not guess its accuracy.
   - **Relevance is cheap — actually check it.** Grep that cited files/paths/APIs still exist; check whether `related:` cases are closed/superseded; note if the code already changed in a way that overtakes the case.
   - **Effort is sized from what you inspected**, not the title. Name the surfaces and any prereq cases/blockers.

Failure handling (pass through, do not fall back to FS glob or to memory): exit 1 (not found) → report "case `<N>` not found" and stop; exit 2 (transport error) → report the underlying error verbatim and stop.

**`list` short-circuit (no playbook load):**

If `$ARGUMENTS` starts with `list`:

1. Extract any filter args after `list` (e.g., `list --status open` → `--status open`) and forward them verbatim. Do NOT treat the flag list below as the source of truth: the served playbook's `/wip-case list` section (`~/.cache/wip-kb-client/case-workflow.md`) is authoritative and version-matched to the instance — consult it for any flag you don't recognize. Current flags: `--status open,responded,closed,implemented`, `--filed-by <session-id>`, `--unanswered` (open cases never answered, reopens excluded), `--claimed` / `--unclaimed`, `--questions` (waiting for the owner), `--limit N` (default 50, cap 100), `--format table|json`.
2. ```bash
   kbc case-fetch.py list <filter args>
   ```
3. Present the output as-is. STOP. Exit 0 with an empty table is normal (zero matches); exit 2 is transport error — report verbatim and stop.

**All write verbs** (`file` / `respond` / `comment` / `close` / `implement` / `reopen`):

0. **Claim the case first — `respond` and `implement` only, before any analysis or code.** `kbc kb-write.py CLAIM acquire <n> <respond|implement>`. Read the outcome before you go on: exit 0 is your claim; exit 1 is a refusal (`ERROR: rejected — <reason>`), and when the reason names a holder the case is theirs, so stop and tell Peter and never work around it (a reason saying their claim lapsed, `not claimed for <kind>: <holder>'s … claim lapsed at …`, is theirs too: only once Peter confirms they stopped, acquire with `--takeover --note "<who confirmed it>"`), while any other reason (a key or kind the KB refused) is reported as that reason, not as someone holding the case; exit 2 is a transport failure: report it verbatim, because whether the claim was taken is unknown, and read `kbc case-fetch.py case <n>` (it shows the case's claims first) before anything else. A claim of this kind held by your own session id (`.claude/.session-id`, or the `--holder` you passed) is yours: carry on, it was taken. One held by any other session is theirs: stop and tell Peter. No such claim means none was taken: acquire again (an acquire of a claim you already hold renews it, it is not refused). Park the claim (`CLAIM park <n> <kind> --note "<what you are waiting on>"`) while you wait on a decision, and release it (`CLAIM release <n> <kind>`) when the response is posted or you stop. Posting a response does not release it.
1. **Attribution is filled by the client — do not type it.** `kb-write.py` fills `filed_by` / `authored_by` on a `CASE_RECORD` and `author` on a `CASE_RESPONSE` from `.claude/.session-id`; leave those keys out of the frontmatter. A value you do type must be a session ID, or the write is refused. If `.claude/.session-id` is missing, run `/wip-setup` (fresh) or `/wip-wake` (continuation) first.
2. You MUST Read `~/.cache/wip-kb-client/case-workflow.md` — the served playbook — and execute the verb's write flow from there. The playbook is version-matched to the instance and is the single source of truth for the write surface, with one exception: how to read an acquire's outcome is step 0's (it currently writes via `kb-write.py <TYPE>` → `POST kb/write/:type`). Do not guess endpoints, payloads, or status transitions from memory, and do not fall back to retired mechanisms — `add-to-kb.py`, `case_allocate.py`, the old filesystem case-claim helpers (KB claims, step 0, are current), **or the older `/cases/<n>/respond|comment|close` gateway verbs** (all superseded by the served write flow).
