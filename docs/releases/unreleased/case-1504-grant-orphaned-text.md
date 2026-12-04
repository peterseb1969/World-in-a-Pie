---
section: fixes
cases: [1504]
---

### A grant's `orphaned` description says which archived grants it covers

Both `orphaned` descriptions on the Registry's grant models (`NamespaceGrant`,
`GrantResponse`) said a grant archived without a namespace id is never written
orphaned. That holds for one archived effective: an archive may also hold a
grant orphaned with no namespace id, and the restore keeps it orphaned. Both
sentences now name the effective case. `schemas/registry.json`, which carries
the served one, is refreshed with them.
