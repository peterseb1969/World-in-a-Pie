---
section: fixes
cases: [1464]
packages: [wip-client, wip-toolkit]
---

### The merge alignment texts match the alignment at the sites that still lagged

Three statements about a merge with `align_templates` did not match what the
code does. No decision changed.

- **Which rows decide the versions.** The rows of a document a settling pass
  leaves out still decide them: the version that left the document out is
  reported `unplaced` instead of `history`, and the versions those rows name
  stay in scope. Step 3's held probe runs on the rows still arriving: each
  pass takes the rows it left out of the next probe's input, so a document
  already left out is not probed again, while step 4 keeps the rows as they
  reached the settling. `docs/design/merge-template-version-alignment.md`
  (rules and settling order), `_align_merge`, `_pinned_versions` and the
  pre-alignment drop comment said *"only rows the merge writes"* without that
  exception, and the CASE-1409 note also lacked the `versioned: false` replace
  that can be refused at write time (`changed_meanwhile`) while the version its
  row pinned stays reported `mapped`.
- **`align_templates` in the toolkit and the client.** `wip-toolkit restore
  --align-templates` and `RestoreOptions.align_templates` said *"map each
  archive version onto the target version whose schema can take its
  documents"*. Only the versions the arriving documents use — with the
  versions those name — are decided, and each decided version maps; every other
  archived version is history, never judged. Both now read as the served route
  describes it.
- **The draft scope, and the advice for unplaceable documents.** A version is
  in scope when arriving documents pin it, or a version they name does,
  following `extends_version` and `template_ref_version` references to any
  depth (`_reachable` is a closure). The comments on `VersionAlignment.history`
  and `.refused`, the draft refusal reason, `_count_aligned`,
  `_alignment_outcome` and the CASE-1440 note said one hop. And *"migrating
  them and exporting again does not help"* holds on a `versioned: true`
  template, whose superseded rows keep pinning the old version: the
  unplaceable-documents warning now names that condition.

**Action:** none. Apps that quote the toolkit help or the client type's comment
should take it from the served spec again.
