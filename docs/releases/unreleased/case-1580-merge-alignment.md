---
section: fixes
cases: [1580]
---

### A merge's alignment keeps a truncated search's warning across settling passes, and judges an aligned pair by what its endpoints name

A merge whose template versions settle in more than one pass reported
`template_alignment.search_truncated` from the last pass only. A search cut
short in an earlier pass — whose documents stay left out of the merge — lost
its warning when a later pass's search finished. The report's flag is now
the OR of every settling pass's, so the warning stands.

With `align_templates`, a mapped template version pair was compared as the
two sides stored it. An edge type's endpoint spelled two ways with one
resolved id maps — the schema check reads each entry by what it names, the
resolved id when it has one — but the judge then reported the endpoint list
as a field the target kept. The pair is now compared in the form that says
what each side means, so the two spellings are not a kept field.
