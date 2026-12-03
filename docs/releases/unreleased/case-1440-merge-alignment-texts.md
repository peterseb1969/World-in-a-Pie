---
section: fixes
cases: [1440]
---

### A merge says what its draft refusal and its unplaceable documents cover

A merge that refuses an archived draft version, or leaves documents out, now
explains itself the way the code actually behaves. Nothing about the decisions
changed.

- **An archived draft in scope refuses the merge.** The refusal read *"is a
  draft in the archive, yet arriving documents use it"*, and the release note
  said a draft refuses *"against an active definition"*. Both were narrower than
  the rule: scope covers the versions arriving documents pin **and** the
  versions those name through an `extends_version` or a nested
  `template_ref_version`, at any distance along those references, and outside
  `align_templates` a draft refuses against
  **any** other status — active or inactive. The refusal reason, each version's
  `reason` in `template_alignment`, and the `refused` outcome now say the draft
  is in scope.
- **Documents no target version can take** no longer advise *"reshape them with
  wip-toolkit migrate, export again and merge again"*, which does not work on a
  `versioned: true` template: a migrated document's superseded rows still pin
  the old version, which then has to map too. The warning names the procedure
  that does get through — give the target a version whose schema can take them,
  merge again with `align_templates`, then retire that version
  (`docs/design/restore-modes-merge-and-new-namespace.md`).

`docs/design/merge-template-version-alignment.md` is brought in line with the
implementation: a template one install minted is matched by `(value, version)`
rather than refused (the decision contradicted the implementation note below it),
the export rule names `DirectBackupEngine`, whose method it cites, and lists the
two carry conditions it left out — a pin with no version number keeps every
version of its template, and a template whose versions would all be left out
keeps its highest.
