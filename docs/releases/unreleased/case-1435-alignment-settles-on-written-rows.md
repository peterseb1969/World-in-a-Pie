---
section: fixes
cases: [1435]
---

### An aligned merge settles its held documents on the rows it actually writes

A merge with `align_templates` decides which archived template versions the arriving documents can use, and leaves out the documents whose version maps onto no target version. Which documents the target already holds was decided before that, on the whole archive — so the merge planned a document as held, and then dropped another document it depended on. A document identified through one that stayed out (its identity field is a reference to it) was matched against the archived id, which the target does not hold. The merge refused: *"documents it would merge reference 1 document(s) that align_templates left out as unplaceable"*, even though the target held a copy of that document under its own id.

Settling now runs to a fixed point: when a pass leaves documents out, the held check runs again on exactly the rows the merge still writes, until nothing new is left out. And a document the target holds keeps the identity the target holds it under even when its own row stays out, so a document naming it resolves to the target's copy rather than to a missing one.
