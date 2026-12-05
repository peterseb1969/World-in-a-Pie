---
section: fixes
cases: [1585]
---

### An upload's custom metadata is depth-bound before the bytes are stored

A `custom` nested deeper than the store accepts was uploaded to the object
store first and refused only when the File document was inserted — a 500, and
bytes left with no file record. How deep the store takes a custom depends on
the shape of its nesting: a custom that is one container kind throughout is
stored to 178 levels, a list-heavy mix of the two is refused from 90 (measured
on mongo:7). The upload now refuses a custom nested deeper than 89 levels —
the shallowest depth measured across the nesting shapes — with a 422, before
any bytes are stored. A custom at or below 89 levels uploads as before.
