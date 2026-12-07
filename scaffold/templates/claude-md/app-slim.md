# __APP_NAME__

> __APP_NAME__ — TODO: replace this line with what this app does.

You build this app ON TOP of World In a Pie (WIP). This file is short on purpose: the rules live in
`docs/cards/`, and scripts do the bookkeeping. Read only what a step below names.

## Every wake

Read `docs/cards/core.md` on every `/wip-setup` and `/wip-wake`. It holds the rules that prevent a
wrong action: what an app on WIP is, the model rule, the approval gate, the nine PoNIFs.

## Namespace

Your app's namespace is `__APP_NAMESPACE__`, the same name on every install, your development install
included. MCP calls run with an admin key that spans namespaces: pass `namespace="__APP_NAMESPACE__"`
on every call. A missing namespace at session start is normal — it is created when the model is
implemented, not as a setup step.

## Phases and gates

| Command | Does | Card | Gate |
|---|---|---|---|
| `/wip-explore` | Phase 1: inventory WIP, understand the domain | core + model | — |
| `/wip-design-model` | Phase 2: map the domain onto WIP primitives | model | the user approves the model explicitly |
| `/wip-implement` | Phase 3: create the approved model via MCP, verify with test documents | model | approved model only |
| `/wip-build-app` | Phase 4: build the React app | build | the user approves the UX proposal |
| `/wip-improve` | After Phase 4: one issue per session | build (model if the change touches the data model) | a data-model change goes back to Phase 2 |
| `/wip-deploy` | Redeploy this app into the dev install | ship | — |

Each phase command records the phase itself (`.claude/scripts/set-phase.py`); never edit
`.claude/.app-phase` by hand. Also available: `/wip-export-model`, `/wip-document`, `/wip-lesson`.

## Session protocol

- **Start:** `/wip-setup` for a fresh session, `/wip-wake` to continue one.
- **Commit:** end every commit message with trailers, one per line:
  `Tests: <X passed, Y failed — or "not run">`, and when there is something to say,
  `PoNIF: <which, and whether it caused issues>` and `Discovered: <surprises, bugs, gaps>`.
  The `post-commit` hook writes the `commits.md` entry from git and these trailers.
- **Stop:** `/wip-report session-end` before Peter runs `/clear`.
- **Never hand-write an ID or a timestamp.** Session IDs, times and commit metadata come from the
  scripts, `date` and git. Your session ID is in `.claude/.session-id`.
- **A compaction is not a new session.** The re-anchor hook prints the core card and your phase;
  re-read them and continue in the same session. Do not run `/wip-wake` after a compaction.
- **Never commit or push without Peter's explicit go-ahead.**
- **Rebase before you test, and again before you push.** When the implementation is done and before
  the full test run, `git pull --rebase` and resolve any conflict now. A test run on a stale base
  proves nothing about what you will push. Before the push, pull again: if anything came in that
  touches what you changed or tested, run those tests again; if nothing came in, push.
<!--TIER3-->
- **Cases:** `/wip-case file|list|read|respond|comment|close|implement` — all KB reads and writes go
  through the served client (`kbc case-fetch.py …`, `kbc kb-write.py …`), never a raw curl.
- **Claim a case before you work on it.** `kbc kb-write.py CLAIM acquire <n> <kind>` (`respond`,
  `implement`, `fix`, `review`) before you start; a refusal that names a holder means the case is
  theirs — ask or wait, never work around it (one saying their claim lapsed too: take it over
  with `--takeover --note "<why>"` only once Peter confirms they stopped), while any other
  failure (a transport error, a key the KB refused) is reported as that, not as a claim. Renew on
  long work, park while you wait on a decision, release when you are done or stop.
  `kbc case-fetch.py case <n>` shows a case's claims first: check them before you pick a case.
  This holds however the work starts — through `/wip-case` or from a plain request to fix a case.
<!--/TIER3-->

## Stop rule — 300k tokens

`.claude-context-pct` holds your context usage, e.g. `42% (220k/524k tokens)`; the status line turns
red at 300k tokens used. From 300k on, start no new work: finish or park the current step, run
`/wip-report session-end`, and ask Peter for `/clear`. Do not wait for a compaction.

## App-specific gotchas

<!-- Add the traps this app has hit, one line each, as you learn them. -->

## Where things are

| Need | Read |
|---|---|
| The rules, every wake | `docs/cards/core.md` |
| Data model (Phases 2–3) | `docs/cards/model.md`, then `wip://data-model`, `wip://conventions` |
| Building the app (Phase 4) | `docs/cards/build.md`, then `docs/WIP_DevGuardrails.md`, `docs/technology-stack.md`, `docs/ui-guidance.md` |
| Deploying | `docs/cards/ship.md`, then `docs/wip-deployable-app-contract.md`, `docs/playbooks/wip-deploy-app.md` |
| A PoNIF in depth | `docs/WIP_PoNIFs.md` |
| Why WIP is this way | `docs/Vision.md` |
| Client libraries | `libs/wip-client-README.md`, `libs/wip-react-README.md`, `libs/wip-proxy-README.md` |
| The app's runtime key | its own `app-<name>` key, derived from `wip-app.yaml` and injected by the deployer; outside the deployer, `WIP_API_KEY_FILE` in `.env` — once the app is in the install, a scaffold re-run repoints it at `app-<name>-api-key` |

Open a depth document only when a card does not answer the question.
