# Restore Modes

How an archive gets back into a WIP instance. One upload surface, three modes
that differ in what they preserve and what they refuse:

| Mode | Identity | Target precondition | Use case |
|---|---|---|---|
| `restore` | Preserved — every canonical id kept | Every archived namespace empty | Disaster recovery on the same install |
| `merge` | Preserved — archive as a delta | Target holds live data | Reconciling a fork, importing from another install |
| `fresh` | Re-minted — nothing kept | Every target empty or absent | A live copy BESIDE the original; cross-install cloning |

All three run in document-store's `DirectRestoreEngine`
(`components/document-store/src/document_store/services/backup_engine.py`),
reached via `POST /backup/namespaces/{namespace}/restore` (multipart upload,
streamed to disk), the MCP `start_restore` tool, and
`@wip/client.startRestore`. Restore and merge are also reachable from a
stored backup job; fresh is upload-only. `dry_run` is real for every mode:
preconditions run, the plan is computed and reported, nothing is written —
and the plan survives on the job record (`result`), not just in the progress
stream.

## Shared machinery

**Archive format (v3).** A zip with `manifest.json` and a
`namespaces/<prefix>/` subtree per namespace (`terminologies.jsonl`,
`terms.jsonl`, `term_relations.jsonl`, `templates.jsonl`, `documents.jsonl`,
`files.jsonl`, `registry_entries.jsonl`), plus flat `blobs/<file_id>`
(namespace-agnostic, globally-unique ids). `ArchiveReader`
(`libs/wip-archive/src/wip_archive/archive.py` — moved out of WIP-Toolkit into the
shared `wip-archive` lib by CASE-744) streams entities row-by-row —
whole-member decoding is banned; it took peak RSS from 386 MB to 31 MB on a
90 MB member. An archive may carry several namespaces; the manifest lists
each with its `namespace_config` and per-type counts.

**The Registry is the identity authority.** No mode mints an id locally.
Fresh provisions ids from the Registry per the TARGET namespace's
`id_config`; restore and merge write the archived ids' entries themselves,
after the Registry has raised its prefix counters past them
(`/entries/advance-counters`), so it never mints one again. Composite keys
must match what each owning service would have registered — the shapes live
in `remap_restore.composite_key_for` and cite their source clients, because
a wrong-shaped key does not fail: it silently creates an identity nothing
will ever match.

**Reporting is decoupled.** A restore's job is to get the data in; no
reporting sync runs mid-restore. On completion the engine fire-and-forgets a
namespace-scoped batch sync (`POST /sync/batch?namespace=<target>` — query
parameter, not body) and auto-triggers a namespace validation job
(reference + identity-hash integrity, `validation_job_ids` on the job
record). Verify with `check_reporting_parity` any time.

## Mode: restore

Insert the archive wholesale, preserving every id. Every namespace the
archive carries must be empty on the install; admin permission is required
on each. A stale reporting schema for a target refuses the restore unless
`drop_stale_reporting=true` (a dry run reports the would-drop only).
Composite-key claims are rebuilt from the restored registry entries — a
restore is not just rows, it re-establishes the Registry's dedup state.

## Mode: merge

The archive is a delta against a namespace that already holds data. Two
passes, because documents cannot be merged under definitions the two sides
disagree on.

**Where it writes.** Each archived namespace merges into its own name, except
where the request redirects it: `target_namespace` for the one namespace of a
single-namespace archive, `namespace_map` for a multi-namespace archive,
naming a target for EVERY namespace it carries and giving each source its own
target. A redirect re-scopes the arriving rows — namespace fields, Registry
composite keys and their hashes — and rewrites the references between the
moved namespaces to the names they now have, so nothing lands pointing at a
namespace this install does not hold. Each target must exist (a merge never
creates one) and the caller must be admin on it, as on every namespace the
archive carries. Because ids are preserved, the redirected namespaces' ids
must be free here: the redirect serves an archive from another install, or
from namespaces since deleted. N:1 collapse stays fresh's, where ids are
re-minted and a collision pass can compare the folded sources.

**Pass 1 — definitions, matched by content.** Terminologies, terms and
templates are compared by content, not id, so an archive from another
install works with no extra parameter; the pass also learns which
definitions are the same thing under different ids, producing the id
mapping pass 2 rewrites with. Incompatible definitions refuse the merge.
Changing the target's definitions is opt-in and split deliberately:
`add_missing` inserts terminologies and templates the target lacks;
`extend_terminologies` adds missing terms; `carry_retirements` retires the
target's active terms the archive retired, with the archive's reason and
replacement. With all three off a merge changes none of the target's
definitions: a term the archive retired stays active, and the merge reports
how many. Where a definition matches but its label, description or a term's
names differ, the target's win and the difference is reported; under
`extend_terminologies` the target's copy of an active term also gains the names
only the archive's copy has (a target term that is not active — deprecated or
inactive — gains none, and a term the archive retired gives none), and the
report names the names kept and added. A
term's names compare as a set, one per (value, type, language), each name
whole: a name whose description, source or preferred flag differs is a
difference too, and the target's copy stands. A terminology's
`unique_names` is judged by its effect, as def-store judges a term write
against the terms of the terminology's own namespace: where the terminology
the terms land in holds it (the target's, an externally mapped one, or one the
merge adds), the merge refuses only if a term or name it adds would give that
name to a second active term — terms the target retired, or this merge
retires, bear none, and a name two target terms already share is the target's
own state and refuses nothing — matched as def-store matches (lower-cased
unless `case_sensitive`) and reported as stored; otherwise the target's
setting stands and the difference is reported.

Both sides are compared as their models read them: a field a row lacks
(written before the field existed) counts as the model's default, nested
models included — a template's fields, rules and reporting, a term's names,
a terminology's metadata. Fields computed from other entities (a
terminology's `term_count`, a term's `terminology_value`) are not compared.
References to templates compare by the template they name: an edge type's
endpoint lists and a field's `target_templates` as sets, a legacy bare-value
entry as the target's template of that value, and an edge type's
`source_ref` / `target_ref` constraint not at all (it is derived from the
endpoint declaration when the template is served). The defaults are
generated from the def-store and template-store models
(`components/document-store/scripts/generate_definition_defaults.py`), and a
contract test fails when they fall behind. A refused merge records its
incompatibilities, with both sides' values, on the failed job's `result`
(`result_kind: merge_refused`), up to 1000 (`incompatibilities_truncated`
counts the rest); a value a side's row does not hold is shown as
`{"absent": true}`, not as the default it was compared as. The error message
names the first five.

Templates are compared per `(value, version)` by default, and the archive's
`template_id` maps onto the target's by value, whichever versions each side
holds: a template's id is the same in every version, so a reference to it
names the same template either way. Version numbers are per install, so an
archive whose history runs to v6 never lines up with a fresh bootstrap's v1;
a template the target holds with no version number in common is refused,
naming `align_templates`, which matches templates by value and decides only
the archive versions the arriving documents use, each mapped onto the target
version whose schema can take its documents; the versions none uses are
history, never judged (`docs/design/merge-template-version-alignment.md`).

**Pass 2 — documents, under `on_clash`.** `skip` (default) keeps the
target's version of a clashing identity. `overwrite` appends the archive's
latest version on top of the target's head, preserving both histories (on a
`versioned:false` template it replaces the single version in place). A
clash whose archive copy equals the target's (data, the resolved references,
`metadata.custom` and the status, as document writes compare them; a deletion
or a revival is a difference) is left alone under
either policy: a new version that changes nothing is noise. That comparison
runs only where documents are written, so the plan (and the dry run) counts a
clashing document as `not_compared`, never as unchanged or clash. After the
documents, the `reference_count` (and the status that follows it) of every
file the merge can have changed is recounted: the namespace's files and every
file its documents reference, wherever it lives. The count follows the rule
document writes keep: one per `file_references` entry naming the file, across
the head (highest active) version of each document in any namespace, so a
reference from another namespace keeps the file counted. A version
`older_versions: keep` leaves active does not count: an edit or a delete of
the document releases only its head's references, and a count that included
it would never come down. The recount runs even when the merge fails
part-way, since documents are written before files.
`newer` does what `overwrite` does only where the archive's copy has a more
recent `updated_at`; ties and missing/unparseable timestamps keep the
target's and are reported as job warnings — across installs `newer` is only
as reliable as the two machines' clocks.

**Different-namespace target.** A merge may write into a namespace other
than the archive's: identities are rehashed for the target's composite-key
scope, and a free-ids pre-check plus a pre-write reference check run first —
a merge lands in a live namespace that cannot be deleted to recover, so it
verifies before it writes. Clash policies refuse at the API surface when
sent with a plain restore (nothing can clash in an empty target; silently
accepting the option would misreport what ran).

**Bootstrap-record collisions between app-derived namespaces.** Scaffolded
apps historically minted their bootstrap provenance template under one
shared value, `BOOTSTRAP_RECORD`, with per-app shapes that drift — so any
merge of two app-derived archives refused at pass 1 on that one template.
The scaffold now namespace-prefixes the value (`KB_BOOTSTRAP_RECORD`,
`CT_BOOTSTRAP_RECORD`, …), which prevents the collision for newly
bootstrapped namespaces and makes a merged-in record self-labeling: a
prefixed bootstrap record inside a merged namespace announces which
namespace's bootstrap it documents. For EXISTING namespaces that still
carry the unprefixed value, there is no drop parameter and no platform
special-case: the remediation is the target-side converge below, made of
first-class operations. What the platform guarantees:

- **A template's or a terminology's status alone never refuses a merge.** A
  retired template version or terminology whose content otherwise matches the
  target's is the same definition; the target keeps its own status, and the
  difference is reported. Any substantive content difference (a template's
  schema, a terminology's non-cosmetic fields) still refuses.
- **A backup leaves out the inactive template versions nothing in the
  archive needs** (unless `include_inactive_templates`). It still carries
  every inactive version a document row of any status is pinned to, every
  version a carried template extends or pins as a nested template
  (`template_ref_version` / `array_template_ref_version`), and the highest version of a template
  whose versions are all inactive.

**The recipe: converge the target, then merge with `align_templates`.**
Matched by `(value, version)`, the drifted template refuses the merge.
`align_templates` alone does not get through either when the drift is the
usual kind — one app added mandatory fields (WIP-KB's record requires
`title` and `authored_by`; the scaffold's plain record does not): the
archive's records carry fields the target's schema lacks, so no target
version can take them and they are reported unplaceable. What gets through
is one more version of the TARGET's template that can take them:

1. Post the target's template again (an ordinary template update) with the
   **archive's field definitions copied verbatim** from the archive's
   `templates.jsonl` — every key of each field, since alignment compares
   field definitions exactly — plus the target's own other fields, made
   optional. Identity fields, `usage` and `versioned` must already agree;
   if they do not, the two templates are different templates and no
   version can join them.
2. Dry-run the merge with `align_templates` and read `template_alignment`:
   `unplaceable_count` must be 0. Only the archive versions the arriving
   documents use are decided, and each maps onto the target version whose
   schema is identical, else onto the latest active one that can take it. A
   document is placed whole or not at all, so an archive version still
   listed as unplaced (an older shape a migrated record's superseded row
   pins) gets a converge version of its own, built the same way from that
   version's fields.
3. Merge for real with `align_templates`.
4. Deactivate the converge version(s). The merged records stay pinned to
   them (a retired version keeps resolving its documents), and the app's
   own writes go back to resolving its usual version.

Both provenance trails survive, each record with its own data; the cost is
that the merged records are no longer self-labeling — their origin is in
the merge job's `template_alignment` report, not on the rows. Do not run
CASE-1101's older converge-and-migrate recipe first: `migrate` on a
`versioned: true` template leaves the superseded row pinned to the old
version, which then has to map too. Pinned by
`components/document-store/tests/test_case_1159.py`.

## Mode: fresh

Nothing is kept. Every terminology, term, template, document and file is
registered anew with a Registry-minted id, and every reference between them
is rewritten. That is what lets a namespace be restored beside the one it
came from — two live copies cannot share a canonical id.

**Where new identities go.** A single-namespace archive takes
`target_namespace`. A multi-namespace archive takes `namespace_map` — an
explicit `{source: target}` covering EVERY namespace it carries. There is no
implicit default: an unmapped namespace restored to its old name would
collide with the live original, which is the accident this mode exists to
avoid. A target may equal its source name only when that namespace is empty
or absent (the per-target emptiness check enforces it). Several sources may
collapse into one target (N:1). Admin permission is checked per target.

**N:1 collisions refuse at plan time.** The Registry's composite key is an
upsert: two sources claiming the same key (e.g. the same template value)
would not fail — the second claim silently RESOLVES to the first entity,
merging definitions that may disagree. `RemapCollisionError` lists the
colliding keys instead; merging same-keyed content is merge-mode's job.
Identity-less documents are exempt (an empty key opts out of dedup by
design). For an N:1 target's namespace config, the first mapped source
(archive order) wins; `allowed_external_refs` naming other archive sources
follow the map, names outside the archive are kept.

**Type-major planning, one shared remapper.** Planning
(`remap_restore.plan_multi`) walks entity types in dependency order
(terminologies → terms → templates → files → documents); for each type,
EVERY source is provisioned and its old→new mapping fed into one shared
`IDRemapper` before ANY source's rows are rewritten. Source-major ordering
would rewrite namespace A's documents while namespace B's entities still
map to nothing, leaving cross-namespace references on old ids. Registry
keys build from a GLOBAL old→new map for the same reason: a document may be
pinned to another archived namespace's template (legal on the live create
path — by UUID or qualified `ns:VALUE`; bare values resolve own-namespace
only), and its key must embed that template's NEW id, which its own
source's plan never learns. One identity is provisioned per ENTITY, not per
row — a versioned type's rows share their composite key, so per-row
provisioning collides on the second version.

**Fresh means fresh.** After a fresh restore NO data points to anything
from the original namespaces; history lives in the archive, not in the
restored rows. Beyond ids, this covers reference snapshots: the
denormalized `resolved.namespace` follows the source→target map (a
namespace outside the archive passes through — that entity was not
re-minted, so its snapshot still describes it), and a `lookup_value` that
is a canonical id follows its entity through the id maps. BARE
human-readable lookup values stay: namespace-agnostic text that resolves
in the new context. QUALIFIED reference strings (`<ns>:<id-or-value>`,
split on the first colon — the platform's stored cross-namespace form) are
NOT namespace-agnostic and are rewritten as a whole, in data values and
lookup_values alike: the namespace half through the source→target map, the
rest through the id maps (falling back to the rest unchanged — ids are
re-minted, values are not), keeping the qualified shape because a bare
value resolves own-namespace only. A qualified string whose namespace is
outside the archive passes through whole. The regression test sweeps the
serialized restored row for any old id or source-namespace string —
including the qualified `ns:` prefix forms — so a future snapshot field
that leaks provenance fails the suite by construction.

**Identity hashes.** A document's identity hash is namespace-free and
value-based, so it survives re-minting — unless an identity field itself
holds a canonical id that just changed; those documents are rehashed and
counted in the plan (`rehashed_documents`).

**Crash behaviour: reserved, then activated.** Provisioned entries are
*reserved*, and reserved entries do not resolve. A job that dies before
activation leaves an invisible, reconcilable namespace rather than a
half-live one. Activation runs after every target is written, target by
target, in batches of 500, and is not atomic: a batch that fails leaves the
batches before it (and the targets before it) active. The job then fails
naming, for every target, how many identities are active, failed and not
activated, and that the synonym carry-over and the restore provenance,
which follow activation, did not run. The flip side: a failed remap leaves
reserved identities holding their composite keys, so retrying into the
same target collides — delete the targets or reconcile first; there is no
automatic cleanup. Provisioning is chunked at 1,000 keys per Registry call,
and target namespaces are created (upserted) BEFORE provisioning — the
Registry mints per the target's `id_config` and 404s for a namespace it
does not know. A dry run asks the Registry the namespace upsert with its
dry_run flag, so it meets every refusal the real upsert would, but it
provisions with a stand-in that asks the Registry nothing: it does not
exercise the provisioning itself.

**Result shape.** `result.namespace_map` carries the mapping;
`result.planned` is keyed per source namespace with per-type counts;
`source_namespace`/`target_namespace` remain for single-namespace callers.

## Measured performance

From live runs against localhost (Apple silicon, podman), 2.25 GB clintrial
archive — 252,586 document rows, 235,162 identities, 232,051 synced docs.
Post CASE-740/741 (bulk activation, batch-sync throughput):

- Fresh restore engine total: **3 min 6 s** (was 5 min 58 s pre-fix).
  Breakdown: provision + definitions + documents + file rows ~2 min 30 s;
  570 blobs ~21 s; activation of 235k identities **~8 s** (471 bulk
  activate calls = ⌈235,162/500⌉ at ~65 calls/s — was ~3 min).
- Post-restore namespace-scoped batch sync: **1 min 52 s** (was 13 min 8 s).
  The largest template (156,561 docs) runs at ~1,395 docs/s; its job
  instrumentation reads fetch_ms=70,605 / upsert_ms=40,468 / sibling_ms=2 —
  fetch dominates at ~450 ms per 1,000-doc page, so cursor pagination on
  the document fetch is the known next lever.
- End to end, upload trigger → SQL-readable: **~5 min 30 s** (was ~19 min).
- Restore scales linearly in rows (65,923 rows took 93 s pre-fix at the
  same per-row cost as the 252k run).
- Provisioning emits no progress events (~40 s per 61k identities looks
  stalled at `phase_validate`) — known gap.

## Surfaces

- Route: `POST /api/document-store/backup/namespaces/{ns}/restore`
  (multipart; form fields `mode`, `target_namespace`, `namespace_map`
  (JSON object), `on_clash`, `add_missing`, `extend_terminologies`,
  `carry_retirements`, `skip_documents`, `skip_files`, `batch_size`, `dry_run`,
  `drop_stale_reporting`). Retired toolkit-era params
  (`register_synonyms`, `continue_on_error`) are rejected with 400.
- MCP: `start_restore` (same parameters; `namespace_map` as a dict).
- `@wip/client`: `startRestore(namespace, archive, options)` with
  `RestoreOptions.namespace_map: Record<string, string>` (since 0.45.0).
- Progress: `GET /backup/jobs/{id}` snapshots, `/events` SSE stream,
  `/download` for archives; jobs carry `warnings`, `result`,
  `validation_job_ids`.

## Related

- `docs/uniqueness-and-identity.md` — identity ontology the modes rely on.
- `docs/design/template-identity-unification.md` — template create as
  upsert; why template_id is the stable handle across versions.
- CASE-740 / CASE-741 — activation and batch-sync throughput.
- CASE-744 — moving the archive/remap machinery out of WIP-Toolkit into a
  shared library.
