---
section: fixes
cases: [1583]
---

### A missing pinned version names only the checks the row actually runs

A document pinned to a template version the template store does not have is
reported as `template_version_not_found`, and the message names the checks the
missing version blocked. Before, it always named the mandatory-fields check —
even on a superseded or inactive version, where the mandatory check never runs
(only an active head version is checked for mandatory fields). Those rows now
name only the identity check, when identity was asked, and the message stops at
the missing version when it was not. The issue type, severity and summary
counters are unchanged; no action is needed.