---
section: fixes
cases: [1639]
---

### A business-key reference with an ambiguous identity value is refused as ambiguous, not as not found

A document reference can be given as the target's identity fields
(`{"name": "Europe", "parent": "World"}`). When one of those values was
ambiguous (a reference value several documents carry, a term name several
terms bear), the write was refused as `reference_not_found` ("Referenced
document not found"), although the target existed.

It is now refused with the nested value's own code, `ambiguous_reference` or
`ambiguous_term`. The error names the identity field it is in
(`details.field`) and its candidates, as the same value given in its own
field would be. A key that is ambiguous under one target template is refused
even when another target template matched. A nested value that is missing or
invalid still reads as `reference_not_found`.

**Action:** none. To resolve such a key, give the nested value as a
`document_id`.
