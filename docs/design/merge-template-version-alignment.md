# Merge restore: aligning template versions across installs

**Status:** approved by Peter, 2026-11-07 (decisions below); implemented.
The option is on every merge surface: the restore API (both routes), the MCP
`start_restore` tool, `@wip/client` 0.85.0 `startRestore`, and
`wip-toolkit restore --align-templates` (WIP-Toolkit 0.25.8).

## The problem

Pass 1 of a merge matches templates by `(value, version)`. Version numbers are
coordinates on one install's history, not a property of the schema: an
install that evolved `DOCUMENT` through six versions holds v1–v6; a fresh
bootstrap of the same app holds v1, with today's schema. Merging the first
into the second compares the archive's old v1 with the target's current v1
(they differ, so the merge is refused) and finds no counterpart for v2–v6
(refused, or with `add_missing` inserted beside the target's unrelated v1
under their archived numbers).

An export carries the template versions its documents and carried definitions
need. A version a document row pins, or a carried version extends or nests,
travels even when it is inactive. A pin that names no version — a document pin,
or a nested pin, on a row stored before the pin had to name one — keeps every
version of its template. And a template whose versions would all be left out
keeps its highest one: other definitions name templates by id and the
template's Registry entry travels, so the template itself never vanishes from
the archive (`DirectBackupEngine._template_versions_to_leave_out`;
`include_inactive_templates` keeps every version regardless). The source's
retired history therefore arrives in the archive, and is compared like a live
definition.

Observed on dev-test: a kb archive with 11 of 27 templates at v2–v6 could not
be merged into a freshly bootstrapped kb at all.

## What stays fixed

- **No silent re-pinning.** Moving a document to another template version
  changes its contract. The platform never does it implicitly
  (`docs/design/template-identity-unification.md`: migration is always
  explicit). Whatever is proposed here is an opt-in strategy; the default
  merge keeps refusing.
- **Identity is safe to re-pin within one template.** `identity_fields` are
  immutable across versions, and a document's Registry key is
  `(namespace, identity_hash, template_id)` with no version in it, so a
  re-pin changes neither.
- **Report, never force.** A document no target version can take is listed
  and left out, not written.

## Proposal

A merge option, `align_templates`, off by default. With it, pass 1 treats
templates as follows.

1. **Match by value.** Each archive template matches the target template of
   the same value; the mapping archive `template_id` → target `template_id`
   is recorded once per value, not per version.
2. **Map the versions the documents pin onto target versions by schema.**
   Only the versions step 4 puts in scope are compared. An archive version
   maps to the target's version whose schema it equals under the defaults
   rule (fields, identity_fields, rules, usage, versioned, endpoint lists),
   else to the target's latest active version **if** the archive version's
   schema is compatible with it. "Compatible" is the migration
   eligibility verdict template create already reports in its schema diff
   (`docs/api-conventions.md`, template upsert): added optional fields are
   eligible, and so are removed fields that are empty in every arriving
   document pinned to that version; type changes, newly-required fields,
   modified fields, and any change to identity fields, rules, usage,
   `versioned` or edge endpoints are not.
3. **Documents follow their version.** Each archive document is written
   pinned to the target version its archived version mapped to. A document
   whose version mapped nowhere is listed in the plan
   (`unplaceable_documents`, with its template and, per version, the
   reason) and not written. Only rows the merge writes count, except the rows
   of documents a settling pass leaves out: those keep counting, which is what
   reports the version that left them out as `unplaced` rather than `history`
   (see *Settling order and scope*). A document the target already holds
   (same `document_id`, or the same identity on the aligned target template)
   writes nothing under `on_clash=skip`, nor when the two copies are
   identical, nor under `newer` when the archive's copy is not strictly
   newer: it neither decides whether a version can be
   placed nor is listed (`held_by_target_count`). One the archive wins under
   `overwrite` or `newer` writes only its head row — on a `versioned: true`
   template appended on top of the target's head, on a `versioned: false` one
   replacing the single row in place — so only that row pins a version; the
   rest of its archived chain counts as `held_rows`. An edge
   `drop_unresolved_edges` leaves out (an endpoint this install does not hold)
   is decided before the alignment and writes nothing, so it pins no version
   and is not counted.
4. **History versions are not definitions to add.** An archive version that
   no arriving document pins, either directly or through a version reference
   (normally the source's retired history, or a draft nobody activated) is
   neither compared nor added, whatever its status. The versions decided are
   the ones arriving documents pin, and the versions of aligned templates
   those name (an `extends_version`, a `template_ref_version`), transitively.
   Among them, a target draft is never
   a version to map onto, and an archived draft is refused (no document can
   be written against a draft, so an archive that holds one in scope — pinned,
   or named by a version that is — does not hold what it claims). See *Settling
   order and scope* below.
5. **Different identity is still a fork.** An archive template whose
   `identity_fields` differ from the target's is refused, as today; that is a
   different template, not a version of this one.

The dry run reports the whole alignment: per template, which archive versions
map to which target versions, which are history, and which documents cannot
be placed. It is on the job's result under
`namespaces.<ns>.template_alignment` (`templates[].versions[]` with
`archive_version`, `target_version`, `outcome`, `rows`, `held_rows`,
`history`, `reason`; `history` is true exactly when `outcome` is `held` or
`history`, the versions alignment does not decide; `outcome` is one of `mapped`, `unplaced` (used, no target
version takes it: its documents are left out), `held` (used only by documents
the target already holds), `history` (used by nothing that arrives) and
`refused`;
`unplaceable_documents`, capped at 200, with `unplaceable_count`,
`unplaceable_truncated`, `held_by_target_count`, and `search_truncated`, true
when the search in step 6 stopped early), and on the merge's
restore provenance. A merge the alignment refuses carries the same account on
its refusal (`template_alignment` beside `incompatibilities`). A merge with `skip_documents` settles the versions
against no documents, so it lists none.

## What this does not do

- **Data-level validation of each document.** Step 2 decides at schema level,
  per version, not per document. A document that is valid under its archived
  version is valid under a compatible target version by construction, except
  where the target adds a constraint the schema comparison cannot see (a
  narrowed enum, a new pattern). Those cases are refused at step 2 as
  incompatible, never discovered per document. Moving data across an
  incompatible change is not solved by running `wip-toolkit migrate` and
  merging the result: on a `versioned: true` template `migrate` leaves each
  document's superseded row pinned to the old version, which the archive
  still carries and pass 1 still has to place. The procedure that does work
  — converge a version of the TARGET's template that can take the archive's
  documents, merge with `align_templates`, then retire that version — is in
  `docs/design/restore-modes-merge-and-new-namespace.md` and pinned by
  `components/document-store/tests/test_case_1159.py`.
- **Changing the target's templates.** The target's versions are never
  edited; `add_missing` keeps its current meaning for templates the target
  lacks by value.

## Decisions (Peter, 2026-11-07)

1. **Schema-level check only.** Step 2 decides per version, from the two
   schemas; the merge does not validate each document's data. Data that has
   to change to fit the target is not converged by migrating the archive and
   merging it again (a `versioned: true` template keeps its superseded rows
   pinned to the old version, which then has to map too); see
   `docs/design/restore-modes-merge-and-new-namespace.md` for the
   target-side converge that does.
2. **A template one install minted is matched by number, not aligned.** Where
   the archive's `template_id` is the target's template of the same value, the
   versions are already one entity's coordinates and line up by number, so the
   option has nothing to do for that template: it is matched by `(value,
   version)`, as without the option, and not refused. An archive that mixes
   such templates with another install's is handled template by template. See
   *Detecting "the same install"* below.
3. **The option is named `align_templates`.**

## Implementation choices (for review)

These follow from the decisions above; the design did not spell them out.

- **Detecting "the same install".** An archive records no install identity
  (`source_install` carries format versions, `source_host` is a hostname that
  changes per pod). The signal is the template itself: an archive template
  whose `template_id` equals the target's template of the same value was
  minted by the same Registry, so its versions are coordinates on the same
  entity, and already line up. Such a template is matched by `(value,
  version)` under `align_templates`, as without the option, so an archive
  that mixes it with another install's templates is aligned template by
  template. (It used to be refused, with advice such an archive could not
  follow.)
- **A document is placed whole or not at all.** A document's chain carries
  every version row, and each row pins its own template version. If any row
  pins a version that maps nowhere, the document is listed as unplaceable
  and not written: writing it without those rows would drop history, and
  writing them would pin versions the target does not have.
- **Renames are not followed.** A field the target renamed reads as one
  removed and one added field. The removed one is eligible only if empty in
  the arriving documents; moving data from the old name to the new one is a
  data change, which is `wip-toolkit migrate`'s job.
- **Version references inside templates follow the alignment.** A template's
  `extends_version` and a field's `template_ref_version` /
  `array_template_ref_version` name versions of another template; they are
  compared through that template's alignment, not as raw numbers. Templates
  can name each other's versions, or their own, so they are not mapped one
  after another. Each archive version starts with every target version its
  schema matches with those references left aside (the same schema, or the
  target's preferred version when compatible). A candidate is dropped while
  a version it pins is not a candidate of the archive version it stands for,
  until nothing is dropped. Each version then takes a candidate, preferred
  first, backing out of a choice that leaves another version with none, so a
  mapping is not missed because the first preference did not work out. Every
  version may also stay unplaced, as its last option, and the assignment kept
  is the one that places the most versions, so one version that fits nowhere
  never costs the others their mapping. Every
  mapping is written before any version is compared, and each mapped version
  is checked against its target version with the other mappings in place,
  which unmaps one that no longer holds: **every version reported as mapped is
  consistent with every other mapping.** A version whose candidates were all
  dropped is never mapped onto a target version by its archived number —
  those numbers are another install's — it is reported unplaceable, with the
  reason: that its version references do not line up with the other
  templates', or what differs from the target's preferred version.

## Settling order and scope (Peter, 2026-11-16)

Alignment drew findings in five places within two days, each from deciding
one condition on the evidence pass 1 happened to have. Pass 1 sees template
rows only. Which versions the arriving documents pin is known once the
documents are read, and which documents the target already holds is known
only once pass 2 has matched files and documents to a fixed point: a
document identity can hash another archived document's id, or a file's,
which only that matching turns into the id the target holds. So:

1. **Pass 1 matches aligned templates by value and decides no version.** The
   template-level refusal (different `identity_fields`, `usage`,
   `versioned`) stays in pass 1.
2. **Edges left out are decided first.** `drop_unresolved_edges` takes out an
   edge whose endpoint this install does not hold. The reference check settles
   that ahead of the alignment and carries it through (`dropped`), so a
   dropped edge writes no row, pins no version and is counted nowhere.
3. **Held documents come from pass 2's own matching.** The merge plans
   files and documents against the target on copies, as pass 2 does, and
   takes the documents it finds as clashes; each is decided by the clash
   policy's own rule (`skip` writes none; `overwrite` and `newer` write the
   head of the ones the archive wins, `_archive_wins`, appended as a new
   version on a `versioned: true` template and replaced in place on a
   `versioned: false` one). That is the only rehash; nothing else hashes
   identities ahead of it. Re-pinning changes only `template_version`, and
   the identity hash has no version in it, so the matching never depends on
   the version mapping.
4. **Then the versions are decided:** the ones the rows the merge writes pin,
   and the versions those name, transitively. Everything else is history. Rows
   that write nothing pin nothing — the dropped edges of step 2, the held
   documents of step 3, and everything but the head row of a clash the archive
   wins. One group counts although nothing is written for it: the rows of a
   document an earlier settling pass left out (step 7), which count as they did
   in that pass. That is what reports the version which left them out as
   `unplaced` rather than `history`, and keeps the versions they name in
   scope.
5. **Status is judged on those versions only.** A target draft is never a
   candidate; an archived draft among them refuses the merge; active against
   inactive maps, and the target's status is kept and reported. So is every
   other field in which a mapped pair differs (a label, an optional field
   only the target has): the schema check that mapped the pair allowed it,
   so it never refuses, and the target's copy is kept and reported (a
   "target's … kept" line on the job's log, counted in `target_wins`). References are compared remapped, with version numbers
   in the target's numbering, in the form that says what each side means
   (`_comparable`), so an endpoint spelled two ways with one resolved id is
   not a kept field; the version number itself is the mapping, not a
   difference.
6. **The search places as many versions as it can.** Each version may stay
   unplaced as its last option; a version that fits nowhere is reported
   `unplaced` and does not stop the search for the others. The search stops
   after 10 000 nodes and takes the best assignment found by then; one that
   reaches Python's recursion limit first takes the best found so far, or
   none, leaving every version unplaced. Either stop sets `search_truncated`
   on the report and logs a warning: a version left unplaced then may have
   had a place the search did not reach.
7. **Settling repeats until a pass leaves nothing new out.** A document is
   recognised as held only while the archived document its identity names is
   still arriving. So leaving one out unholds the document identified through
   it, which then pins versions the first pass never counted. Step 3 runs
   again on the rows still arriving, the ones it reports as held included,
   and a pass takes the rows it left out of the next probe's input. Step 4
   keeps the rows as they reached the settling, left-out ones included, which
   is what keeps such a document's version reported `unplaced` instead of
   `history`. The pair runs again, and again, until nothing new stays out;
   only rows leave, none return, so the passes end. A repeat re-decides every
   version the pass before it decided, so the plan's tallies are rewound to
   what they held before the first settling and the last pass leaves the
   account the job reports, with one exception: the left-out documents are
   every pass's, not checked again against the last. A later pass can map a
   version that left a document out in an earlier one (its check loosens
   when a version it references comes into scope); the version then reports
   `mapped` while that document stays out.
8. **One account per version.** Every archived version of an aligned
   template is reported with its `outcome` and reason, on the merge's result
   and on a refusal alike.

The cost: with `align_templates`, files and documents are planned once per
settling pass and once more for the merge — at least twice, more when a pass
leaves documents out — under every clash policy.

The plan is not a lock: a `versioned: false` head counted as written can
still change on the target before the merge reaches it. That replace is
refused and keeps the target's row (tallied `changed_meanwhile` and warned
about), while the version its row pinned stays reported `mapped` — the
alignment counted the row it tried to write.

