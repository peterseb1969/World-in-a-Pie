# Backup & restore — the ritual, the verification, and the sharp edges

The operational contract for restoring a WIP instance. Written after a real
incident chain (July 2026): a restore into a kept PostgreSQL volume produced a
**silently empty reporting layer** — every doc-type sync failed on
schema-drifted bookkeeping tables while stale pre-existing copies of the same
tables shadowed the real data, and the diagnosis took hours. Everything below
exists so that class of failure is either impossible or loud.

---

## The ritual: a full restore wipes BOTH volumes

MongoDB is the source of truth; PostgreSQL is a derived reporting layer. A
restore therefore replays documents into Mongo and lets reporting-sync
repopulate postgres. The rule that makes this safe:

> **When you wipe, wipe together.** A full restore starts from an empty Mongo
> AND an empty postgres. Restoring into a kept postgres volume is exactly the
> incident trigger: tables created by older code versions keep their old
> shape (`CREATE TABLE IF NOT EXISTS` silently no-ops on them), and data
> synced under previous schema layouts survives as authoritative-looking
> fossils that shadow the freshly restored namespaces.

The clean sequence on a compose/dev install:

```bash
wip-deploy nuke --name <install> --remove-data --yes   # keeps secrets/
wip-deploy redeploy --name <install>                    # fresh empty volumes, bootstrap re-runs
# then restore the archive (Console, MCP start_restore, or REST)
```

Secrets under `~/.wip-deploy/<install>/secrets/` deliberately survive the
nuke — the same API keys and Dex passwords work after the cycle. (Caution
from a second real incident: `nuke` scopes by compose project, but WIP
containers use fixed names — with **two installs on one machine**, prune the
dormant one with plain `rm -rf ~/.wip-deploy/<name>`, never `nuke`.)

On k8s, deleting the namespaces' PVCs (or the namespaces themselves) plays
the same role; restore into absent namespaces only.

**Namespace deletion does not substitute for the postgres wipe.** Deleting a
namespace drops its postgres schema, but the global sync bookkeeping tables
are not namespace-owned and survive — with whatever shape the code that
created them had. Only the volume wipe (or an explicit migration) renews them.

**Restores run one at a time.** One restore or merge, of any mode, runs on an
instance at a time: starting another while one is running answers 409 naming
the running job. Restore several archives one after another, waiting for each
job to finish. Dry runs, backups and validations are not held back. A restore
a crashed process left running is failed when document-store next starts,
which frees the instance for the next one.

That recovery assumes document-store runs as **one process** per install
(one replica, one uvicorn worker), which is what wip-deploy renders and what
its tests hold it to. On Kubernetes its Deployment uses the `Recreate`
strategy, so an update stops the old pod before it starts the new one: a
rolling update would run both for a moment. Do not scale document-store out by hand: on start, a
second process would fail the first one's running backups and restores and
release the restore claim while that restore is still writing.

---

## Taking the backup: stop the writers first

A backup is **not a point-in-time copy**. The engine reads each namespace one
entity type at a time (terminologies, terms, term relations, templates,
documents, files, Registry entries), each with its own cursor, and MongoDB as
WIP runs it (a single node, no replica set) has no snapshot read that would
make those reads one moment. A term or template created after its type was
read, and used by a document read later, lands in the archive as a reference
to something the archive does not carry; an entity deleted in between leaves a
Registry entry without its entity, or the reverse.

So take a backup while nothing writes to the namespaces it covers: stop or
pause the apps that write there. The backup checks what it can. It counts each
entity type before reading, counts what it read, and counts again afterwards.
When the numbers differ, entities were created or deleted during the backup,
and the job gets a warning naming the namespace, the type and the three
counts. Take the backup again. Matching counts do **not** prove the archive
consistent: an update, or a create and a delete of the same type, leaves them
equal. Restoring the archive is the full check, because a restore that writes
data starts a validation job that resolves every reference.

---

## What the restore verifies for you

A restore never stops on reporting. The documents are what a restore protects,
and the reporting tables are derived from them: a namespace whose tables were
missing the whole time still ends up correct once the batch sync lands, while a
restore halted halfway leaves data unrestored. So the engine checks reporting at
two points, and only the one before any write can refuse the job:

(This section describes `mode=restore`, the wholesale restore into an empty
target. For merging an archive into a namespace that already holds data, see
the next section — the preconditions differ.)

1. **Precondition (before anything is written):** the target namespace must
   be empty in Mongo AND its reporting schema must be absent/empty. Stale
   reporting tables fail the job with a message naming the remedy:

   ```
   Re-run with drop_stale_reporting=true to drop it, or clear it manually.
   ```

   `drop_stale_reporting` (REST form field on restore start; parameter on the
   MCP `start_restore` tool) is the explicit opt-in that drops the stale
   schema first. Unusable bookkeeping tables (pre-namespace-keying shape)
   also fail here — loudly, before any write, instead of as silent per-type
   sync failures afterwards.

2. **Verification (after the documents, never a halt):** the restore triggers
   the namespace batch sync, waits while reporting-sync says it is still
   working, and records the **verdict reporting-sync computed** — the tables,
   their shape, and the expected-vs-actual row counts of every sync-enabled
   template, plus the term tables and registered views. A `failed` or
   `unverified` verdict **reporting-sync answers with** completes the job **with
   a warning** naming the re-sync to run; the restore's data is already in
   MongoDB. A verdict recorded without an answer to record is recorded on the
   job and not warned about: the documents were skipped, there was no
   reporting-sync to ask, or the answer carried no verdict.

   The wait is bounded: it lasts while rows keep landing and gives up after
   60 s without progress (or 30 min overall), so a stuck sync delays the
   verdict and never the restore.

If reporting-sync is not deployed (the core preset), the verification phase
records `unverified` without a warning of its own — but the run is not silent:
the calls fail against a service that is not there, so the precondition before
any write warns once that reporting-sync was unreachable, and a second warning
names the targets whose stale-reporting-schema gate did not run. A restore
never fails because the optional reporting layer is absent.

**The verdict is on the job.** A completed restore or merge carries
`result.reporting_verification` on its job snapshot, so a script can tell a
verified restore from one that could not be, without reading `warnings`:

```json
"reporting_verification": {
  "status": "failed",
  "namespaces": {
    "kb": {
      "status": "failed",
      "reason": "BOOK: 3 of 10 live documents have rows; term_relations: 0 rows where 7 are expected",
      "reasons": [
        {"kind": "template", "name": "BOOK", "issue": "count_mismatch",
         "detail": "BOOK: 3 of 10 live documents have rows",
         "expected": 10, "actual": 3},
        {"kind": "table", "name": "term_relations",
         "issue": "term_relations_mismatch",
         "detail": "term_relations: 0 rows where 7 are expected",
         "expected": 7, "actual": 0}
      ]
    }
  }
}
```

Each namespace the run wrote gets one of:
- `verified`: every check ran and found nothing missing.
- `failed`: a check proved rows or tables missing. `reasons` lists each one:
  `kind` (`template`, `table`, `view`, `namespace`), `name`, `issue`, a
  one-line `detail` and, where the check has them, the expected and actual
  counts. A template of another namespace that the documents use is named by
  its owner (`other-ns:BOOK`); the bare value is the namespace's own
  template. `reason` is those `detail` lines joined with `; `, shortened to
  the first three plus `(and N more)`. Re-run the batch sync
  (`POST /api/reporting-sync/sync/batch?namespace=kb&force=true`, which
  rebuilds the tables from MongoDB) and confirm with the parity check.
- `unverified`: nothing could be settled — reporting-sync, template-store or
  document-store did not answer (a namespace whose shared templates were never
  swept says `shared_templates_unchecked`), the wait gave out while the sync
  was still running, there was nothing to check (documents skipped), or the
  run did not verify at all. This includes a fresh restore (`namespace_map`),
  which does not wait for reporting: its sync starts when the job completes.
  Nothing here proved a table missing, so re-trigger the plain namespace sync
  (`POST /api/reporting-sync/sync/batch?namespace=kb`) and re-check —
  `force=true` would drop the tables before rebuilding them, and SQL readers
  see relation-does-not-exist while that runs.

`verified`, `failed` and `unverified` are reporting-sync's own verdict, computed
over the tables it owns and recorded as given — document-store keeps no second
copy of the judgement. `status` at the top is the worst of the namespaces'
verdicts, `failed` worst of all. The standing check (below) repairs most gaps
afterwards; confirm with `GET /api/reporting-sync/parity?namespace=kb`.

Whatever the mode, the restore also rebuilds the Registry's **composite-key
claims** for the entries it wrote. Claims are derived state (one row per
namespace + entity type + composite-key hash, naming the entry that owns it),
so they never travel in an archive — but a namespace whose entries have no
claims has lost its uniqueness gate, and the next registration reusing one of
those keys would mint a second entity for one identity. A key already claimed
by a *different* entry is left with its incumbent and reported as a warning.

---

## Merging an archive into a live namespace

`mode=merge` (REST form field, MCP `start_restore`, `@wip/client`
`startRestore`) treats the archive as a **delta** against a namespace that
already holds data, instead of requiring an empty target. Use it to bring a
namespace up to an archive's state without tearing it down, or to fold another
install's copy of a namespace into this one.

**Where it writes.** The URL / `namespace` argument is the permission
anchor, not the destination. A restore or merge writes each archived
namespace to itself. A merge can be redirected: `target_namespace` sends a
single-namespace archive's one namespace into the namespace you name, and
`namespace_map` gives every namespace of a multi-namespace archive its own
target (`{"kb": "kb2", "library": "library2"}`), so two namespaces merge in
one job and keep their ids. A plain restore refuses a `target_namespace` that
differs from the archive's (an id-preserving restore cannot re-namespace
data — merge into the namespace you want, or restore a copy with
`mode=fresh`). Each destination needs admin, must already exist, and one
destination takes one source: folding two namespaces into one is what
`mode=fresh` does. A target the mode cannot honour is refused before any job
starts, never silently replaced. A redirected merge lands rows carrying the
target's name — including the references between the namespaces it moves —
and its archive's ids must be free on this install, which is why the
redirect serves an archive from another install, or from namespaces since
deleted here.

A merge runs in two passes.

### Pass 1 — definitions must be compatible

Before a single document moves, the archive's terminologies, terms and
templates are checked against the target's, **by content, not by ID**. That
matters: two installs that independently created `GENDER` hold it under
different UUIDs, and comparing content recognises them as the same
vocabulary without you having to say where the archive came from. The same
pass learns which definitions are the same thing under different IDs, and the
document pass uses that mapping to repoint incoming data.

Compatible means, per definition:

- **Template** — the target has one with the same value and version and
  identical content, or has none with that value. With `align_templates`
  (below), templates are matched by value instead: only the archive versions
  the arriving documents use are decided, each mapping onto the target
  version whose schema can take its documents, and the versions no arriving
  document uses are history, never judged.
- **Terminology** — the target has none with that value, or has one whose
  terms reconcile.
- **Terms** — extra terms on the archive side can be added; extra terms on the
  *target* side are harmless, since nothing incoming references them.

Incompatible is the leftover: **same name, different content**. A template
with the same value and a different schema refuses the merge, because merging
documents under it would validate one side's data against the other's
contract.

**The default changes nothing.** Verify-only is deliberate: altering a live
namespace's definitions is an active decision, never a side effect of
restoring data into it. Separate opt-ins let the merge extend them, or match
them differently:

| Flag | Effect |
|---|---|
| `add_missing` | Insert terminologies and templates the target does not have |
| `extend_terminologies` | Add terms the target's terminology is missing, and give the target's copy of an active term the names only the archive's copy has — a target term that is not active (deprecated or inactive) gains none, and a term the archive retired gives none |
| `carry_retirements` | Retire the target's active terms that the archive retired, with the archive's reason and replacement |
| `align_templates` | For an archive from another install: match templates by value, map each archive version the arriving documents use onto the target version whose schema can take its documents, and re-pin the documents. Versions no arriving document uses, either directly or through version references (`extends_version`, `template_ref_version`) followed transitively from the versions they pin, are history and are never judged. Documents no target version can take are listed on the job (`template_alignment.unplaceable_documents`) and not merged; each version's `outcome` (`mapped`, `unplaced`, `held`, `history`, `refused`) is on `template_alignment.templates[].versions[]`. To bring such documents in, converge a target version that can take them (`docs/design/restore-modes-merge-and-new-namespace.md`). A template that is the same on both sides is matched by version number, as without the option |

They are separate because allowing new vocabulary entries is not the same
decision as allowing new schemas.

Where a definition matches but its **label, description or aliases differ**,
the target's win — and the difference is reported, in the job output and the
dry run. Losing a label silently is the kind of change you otherwise discover
much later, from a UI that no longer says what you expect.

### Pass 2 — documents

With a schema both sides agree on, documents merge per identity under
`on_clash`:

- `skip` (default) — target wins; the archive's version is not imported.
- `overwrite` — the archive's **latest** version is appended on top of the
  target's head, adopting the target's `document_id`.
- `newer` — the same write, but only where the archive's copy has a more
  recent `updated_at`.

`newer` compares when the content last *changed*, not when the document was
created: a document created in January and edited yesterday should beat one
created in June and never touched, and the `document_id`'s embedded UUID7
time would get that backwards. A tie keeps the target — equal timestamps say
nothing about which side to prefer, and writing on no information is worse
than leaving a live namespace alone. A missing or unparseable timestamp on
either side also keeps the target, and is reported as a job warning rather
than passing silently.

> Merging between two installs, `newer` is only as reliable as the two
> machines' clocks. UTC removes timezone error, not skew.

Overwrite never splices histories. The target's versions are kept and the
archive's are not interleaved into them — two independent version chains have
no defined order, and merging them would corrupt the `(document_id, version)`
contract. You get the target's history plus one new head. On a
`versioned: false` template the single version is replaced in place instead,
which is that template's own lifecycle.

`older_versions` decides what happens to the target's versions under the new
head:

- `retire` (default) — they are soft-deleted (`inactive`), exactly as a
  normal write retires the version it supersedes. The document has one active
  version.
- `keep` — they stay `active` beside the new head. A document with several
  active versions is legal, like several active template versions, but it is a
  choice: every query by `status=active` returns them all. Reporting still
  holds one row per document (the latest version), and the parity check counts
  documents, not versions, so it passes either way.

A merge refuses outright on one thing no policy covers: **one ID naming two
different entities** across the two sides. Matching is by content, so the same
entity under two IDs is a match; the reverse cannot be resolved, since picking
either side would destroy an identity.

### Preconditions and the dry run

The namespace must **exist**, its reporting schema is expected to hold tables
(so `drop_stale_reporting` is rejected — it would discard the data you are
merging into), and only unusable bookkeeping still refuses. The archive's
namespace config is compared and any drift reported, never applied: the live
namespace's configuration belongs to whoever runs it.

`dry_run` is exact: both passes are computed before anything is written, so
the report is what a real run would do — per type, how many definitions are
already identical, how many would be added, how many map to the target's IDs,
every difference the target won, and the document counts. Documents the
target already holds are counted as `not_compared`, not as unchanged or
clashing: the plan does not read their content, and a real run compares each
one when it writes, leaving an identical copy alone. It still fails on
everything a real run would refuse, a file key another file holds included.

A merge writes in two steps across all the archive's namespaces: every
namespace's definitions (terminologies, terms, relations, templates and their
Registry entries), then every namespace's documents, files and remaining
entries, each followed by its reporting verification. Reporting is the last of
these and refuses nothing: a merge whose reporting layer comes out `failed`
still merged its documents, and says so in its verdict (above). Nothing a
merge has written is undone, and a failure anywhere in the write phase fails
the job with `result_kind: merge_partial`: the merge did not complete, and
the state of the namespace being written is undefined — some or all of its
writes may have landed. `details.written` on the failed job names, per
target, what is known to have landed, possibly nothing. Run the merge again:
a rerun recomputes the plan against what landed, leaves an identical copy
alone, and settles clashes under the same `on_clash`, whatever caused the
rerun.

```bash
# See what would happen, decide, then run it
start_restore(namespace="kb", archive_path="kb.zip", mode="merge", dry_run=True)
start_restore(namespace="kb", archive_path="kb.zip", mode="merge",
              add_missing=True, on_clash="overwrite")
```

The same from the command line:

```bash
wip-toolkit restore kb.zip --mode merge --dry-run
wip-toolkit restore kb.zip --mode merge --add-missing --on-clash overwrite \
    --older-versions retire
```

---

## The one-call diagnosis: the parity verb

Any time the reporting layer "looks empty" or you doubt postgres reflects
Mongo, ask it directly — no psql spelunking:

```bash
# MCP tool
check_reporting_parity(namespace="kb")

# REST
GET /api/reporting-sync/parity?namespace=kb[&include_counts=false]
```

Per sync-enabled template it reports: table present in the namespace's
schema, missing columns (against what the sync itself would build),
bookkeeping row, and expected-vs-actual counts. Namespace-level it reports
schema presence, table count, and whether the bookkeeping tables are usable
at all — a database predating the namespace-keyed bookkeeping shape is named
explicitly, with remediation. `include_counts=false` is the cheap structural
form.

It also covers what reporting derives besides document tables. Every view
registered for the namespace must exist (`views`). With counts, the tables
reporting derives from def-store are checked (`derived_tables`): active
`terminologies`, `terms` and `term_relations` rows against def-store's active
totals, `term_names` rows for every term that has names, and `term_closure`'s
reflexive rows against what its rebuild writes. Each failure is counted in
`derived_issues` and named by an issue code (`terminologies_mismatch`,
`terms_mismatch`, `term_relations_mismatch`, `term_names_missing`,
`term_closure_stale`, `check_failed`). `ok` is true only when all of it
passes, so a namespace whose terms are back but whose relations or closure
are empty no longer reads as verified.

A clean answer settles a sync that is still running only over the surfaces it
compared. A template with `sync_strategy: all_versions` has no expected row
count derivable from one query (`counts_comparable: false` on its row), so its
rows were never compared against its documents, and such a namespace keeps its
`unverified` + `sync_running` verdict until its sync finishes.

## The standing check: reporting repairs itself

The restore checks parity once, within a time limit. A gap that outlives that
window, or appears later (a missed event, views lost in a reporting rebuild),
is caught by reporting-sync itself. Every 300 seconds it runs the parity check
over every active namespace, and repairs what it finds with the narrowest sync
that closes the gap:

| Gap | Repair |
|---|---|
| a template's table missing or short | that template's batch sync |
| `terminologies_mismatch` | the namespace's terminology sync |
| `terms_mismatch`, `term_names_missing` | the namespace's term sync |
| `term_relations_mismatch` | the namespace's term-relation sync (ends with a closure rebuild) |
| `term_closure_stale` | a closure rebuild |
| a registered view missing | the namespace's registered views re-applied |

- A gap is repaired only when two consecutive passes see it, so the lag of
  normal event sync is never mistaken for one.
- A namespace with a batch sync running is skipped for that pass; the
  running sync owns it.
- Each gap gets at most 3 repairs. One that persists past them is logged once
  at error level (`not healed after 3 repair(s)`) and left alone.
- Some gaps are never repaired automatically: a legacy pre-split table,
  old-shape bookkeeping tables, a check that could not run. They are logged
  once at error level as needing an operator.

`GET /api/reporting-sync/parity/status` (admin or service key) shows the last
pass per namespace (its gaps, the repairs made per gap, `not_healing`) and the
recent repairs. The interval and the repair limit are the service's
`PARITY_CHECK_INTERVAL_SECONDS` (0 turns the check off) and
`PARITY_REPAIR_ATTEMPTS`; wip-deploy does not set them, so every install runs
the defaults.

Interpreting it: the `verdict` (`verified` / `failed` / `unverified`) with its
`reasons` is the answer to branch on. Behind it: structural issues → tables
missing/mis-shaped (was the sync broken, or the schema never built?); count
mismatches → sync behind or blocked (check `get_sync_status`, re-run the batch
sync);
`bookkeeping_tables_ok: false` → old-shape database — wipe per the ritual,
or apply the namespace-column ALTER by hand.

Note that the definitions tables (`terminologies`, `templates`, `terms`,
`term_relations`) are batch-synced additively — upsert only, no deletes — so
a row orphaned by a missed hard-delete event survives every batch re-run.
The remediation is a schema-level rebuild, not hand-psql: reporting-sync's
`DELETE /namespace/{prefix}` (atomic `DROP SCHEMA CASCADE`) followed by
`POST /sync/batch` for the namespace, whose definitions companion rebuilds
all four tables alongside the document tables.

---

## Order: restore a namespace's data before anything reserves its name

A platform admin's ID-preserving restore re-creates each namespace under the
`namespace_id` its archive records. A name reserved here **for another id**
belongs to a different namespace, and the restore is refused with 409 (the
job's error carries the Registry's text, naming the reservation and the way
out). So restore the data first, then deploy the apps and create the keys
that reserve its names:

- **A reservation made by an API key** (`POST /api/registry/reservations`)
  mints an id when no namespace of the name exists. Made before the restore,
  it refuses it. To restore now, a platform admin releases it
  (`DELETE /api/registry/reservations/{prefix}`), the restore runs, and the
  key reserves the name again; it then takes the restored namespace's id.
- **A reservation this install's wip-deploy makes for an app** holds no id
  while its namespace is absent, so it does not refuse the restore. Restore
  before the app's bootstrap writes into the namespace, though: a plain
  restore needs the namespace empty, and once the namespace exists the
  reservation holds its id, not the archive's. The API does not release a
  wip-deploy reservation; if one ever refuses a restore, remove the app with
  wip-deploy, restore, and add the app again.

A reservation *holder's* own restore (not a platform admin's) creates the
namespace under the reservation's id instead, and the job warns that the
namespace is not the archived one.

---

## Sharp edge: runtime API keys DO NOT survive the ritual

Two kinds of API keys exist, and the ritual treats them very differently:

- **Deployment secrets** (`~/.wip-deploy/<install>/secrets/`: the master
  api-key, Dex passwords, postgres/garage credentials) — survive nukes and
  redeploys by design. Nothing to do.
- **Runtime keys** — anything created via `POST /api/registry/api-keys` (the
  Console UI or MCP `create_api_key`), including every namespace-scoped
  least-privilege key — live **only in MongoDB**, together with the
  `NamespaceGrant` documents that carry their write permissions. **Backups
  exclude both.** A wipe-restore cycle silently destroys every runtime key
  and every grant, and they cannot be re-registered with the same plaintext
  (the server generates key material and returns it exactly once).

Keys declared in the deploy spec (`--api-key` / `--api-keys-file` at install,
`wip-deploy api-key add` on an existing install, see
`docs/wip-guide.md` §4.3) are deployment secrets and survive. Every runtime
key does not: plan every wipe-restore with a key-re-mint step afterward.
Recreate the runtime keys, re-grant their scopes, and redistribute the new
plaintexts to whatever holds them (client configs, `*-api-key` files, app
env).

---

## Quick checklist

```
[ ] Writers to the namespaces stopped while the backup ran
[ ] Backup taken and verified downloadable (list_backup_jobs / download)
[ ] Backup job's `warnings` empty — a "created or deleted while the backup read them" warning means back up again
[ ] Inventory of runtime API keys + grants that will need re-minting
[ ] Mongo AND postgres volumes wiped together (or target namespaces + schemas absent)
[ ] Data restored before the apps are deployed and before any key reserves the names
[ ] Restore run; drop_stale_reporting only after understanding what it drops
[ ] Job completed — check the job record's `warnings` list, not just its status
[ ] check_reporting_parity green for every restored namespace
[ ] Runtime keys re-minted, grants re-asserted, plaintexts redistributed
```
