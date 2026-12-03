---
section: fixes
cases: [1466]
---

### A backup's unreadable-reference warning covers every namespace it takes

A backup warns about each carried template version whose `extends` or nested
pin slot it cannot read, since a version that row depends on may be among the
ones left out. The warning was gated on the row's **own** namespace leaving
versions out, while the scan follows `extends` and nested pins across
namespaces: a row in a namespace that carried everything could still depend on
a version another namespace left out, and that went unannounced. Now a backup
warns about every unreadable carried row whenever it leaves any version out.

**Action:** where you see the warning, back up with `include_inactive_templates`
to keep every version, or correct the named rows.
