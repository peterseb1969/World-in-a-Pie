---
section: fixes
cases: [1466]
packages: [wip-archive]
---

### A pinned `template_version` that is not a number names the document

A document row's own `version` is counted by `wip_archive.model.row_version`,
which refuses a non-number (`"latest"`, `"1.0"`, infinity) with
`RowVersionError` naming the row. The model read the `template_version` each
document row pins through a bare `int()`, so one of those values ended an
offline `verify` in a `ValueError` traceback instead. It now goes through the
same rule, and the error names the document and the slot it read.

**Action:** none. A `verify` or `inspect` that used to crash now reports the
document whose pinned version is not a number.
