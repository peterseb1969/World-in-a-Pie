---
section: fixes
cases: [1631]
packages: [wip-auth]
---

### A reference by value narrows by its target templates over every document that carries the value

A document reference written as a bare value (`country: "Japan"`) failed as `ambiguous_reference` once more than 20 Registry entries in the namespace carried the value. That happened even when the field's `target_templates` left exactly one document, and also when that document was younger than the 20 the Registry listed. A value spreads that way through identity synonyms: every document of a template whose identity includes the reference field carries it. Imports broke at scale; a 700-row file failed 600 rows.

Document-store now asks the Registry again with the field's templates whenever the first answer was cut short, and decides on that answer. A value carried by one document of the target templates resolves to it, however many documents of other templates carry it. Two or more documents of the target templates stay ambiguous, as before.

`POST /api/registry/entries/lookup/candidates` takes an optional `template_ids` per item: only documents of those templates are matched, counted and limited. An exact entry id is answered unfiltered. wip-auth's `RegistryClientBase.resolve_candidates` passes it as `template_ids=`.

**Action:** none. Rows that failed this way can be imported again.
