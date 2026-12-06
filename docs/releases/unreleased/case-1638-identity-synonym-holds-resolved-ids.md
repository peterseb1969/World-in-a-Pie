---
section: action-required
cases: [1638]
packages: [wip-client]
---

### A document's identity synonym holds the ids its identity references

A document's identity values are registered as a synonym,
`{"@template": <template value>, <identity field>: <value>, …}`. For a term or
reference identity field it held the submitted spelling, while the identity
hash already used the resolved id. So a document whose identity referenced
another document by name became one more bearer of that name. In a tree kept in
one template with the parent in the identity, a bare reference to a node by
name was refused as `ambiguous_reference` as soon as the node had a child, and
a CSV/XLSX import of such a tree by names failed from each parent's second
child on.

The synonym now holds the resolved canonical id, as the hash does. A lookup by
a document's full identity synonym that spells a term or reference field by
name no longer finds it, and a Registry text search no longer finds a document
by the name of what its identity references.

`POST /api/document-store/maintenance/rehash-identities` now also replaces
each document's spelled synonym on apply, through the new privileged Registry
route `POST /api/registry/entries/replace-identity-synonym`. A retired
document's synonym stays inactive until the document is revived. A synonym a
merge copied onto a document from another one stays the other document's: it is
replaced when the pass reaches that merged-away document, so its name keeps
resolving to the survivor. The report
counts `synonyms_replaced` and `synonyms_failed`, and each item carries
`synonym_status`; `@wip/client` types both.

**Action:** after upgrading, run the rehash pass with `dry_run: false` for each
namespace whose templates have term or reference identity fields, and again
after restoring an archive taken before this release. Re-run it while
`synonyms_failed` is above 0.
