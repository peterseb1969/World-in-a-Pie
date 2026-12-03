---
section: fixes
cases: [1466]
packages: [wip-archive, wip-toolkit]
---

### A version slot holding `true` or `false` is refused, not counted as version 1

`wip_archive.model.row_version` counts a row's `version`, and the
`template_version` a document row pins, by coercing the stored slot with
`int()`. A bool is an int subclass in Python: `true` coerced to 1, and `false`
came out as 1 the way an unset version does. So a document whose pin named no
version was reported as pinned to template version 1. A bool in either slot now
raises `RowVersionError` naming the row and the slot, the way `"latest"` or
infinity does — document-store's version-slot checks already treat a bool as not
an int. Document-store types both slots as `int` and turns a submitted bool into
a number, so a bool in an archive row comes from something other than a write
through its API.

**Action:** none. An archive that holds `true` or `false` in a version slot is
now refused with a message naming the row, where it used to load and count that
row as version 1.
