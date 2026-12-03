---
section: fixes
cases: [1466]
packages: [wip-archive]
---

### A pinned `template_version` that is not a number names the document

A document row's own `version` is counted by `wip_archive.model.row_version`,
which refuses a non-number (`"latest"`, `"1.0"`, infinity) with
`RowVersionError` naming the row. The model read the `template_version` each
document row pins through a bare `int()`, so in `verify` and `inspect` a pinned
`"latest"` stopped the run with `int()`'s own words — `invalid literal for
int() with base 10: 'latest'` — naming neither the document nor the slot. It
now goes through the same rule as a row's own version, and the error names the
document and the slot it read.

**Action:** none. A `verify` or `inspect` still refuses such an archive and
exits 1, as it did before; only the message changed.
