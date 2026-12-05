---
section: fixes
cases: [1571]
---

### `/dependencies` no longer claims dependencies when the count is unknown

When `GET /api/template-store/templates/{id}/dependencies` could not
establish whether a template has dependencies — an unknown document count
(`document_count: -1`) and no child template counted, `has_dependencies`
null — its `warning_message` still led with "This template has
dependencies: …". It now leads with "Whether this template has
dependencies could not be established: …", which says what the answer's
own fields say.

When the caller's accessible-namespace list named no namespace at all, the
count's reason blamed a read check that never ran (no namespace was
listed, so none was checked). The reason now says the list named no
namespace. A list that named namespaces but none the caller can read keeps
its "no listed namespace passed the read check" reason.

**Action:** none. The fields behind the answer (`document_count`,
`has_dependencies`, `can_deactivate`, `counts_scope`) are unchanged; only
the warning's text changed.