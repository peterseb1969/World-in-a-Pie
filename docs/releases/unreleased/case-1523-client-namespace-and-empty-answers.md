---
section: fixes
cases: [1523]
packages: [wip-client, wip-react]
---

### Template inheritance lookups and two hooks take a namespace, and Registry calls say when an answer has no result

- **`@wip/client`:** `templates.getChildren(id, namespace?)` and
  `templates.getDescendants(id, namespace?)` send `namespace`, which scopes a
  value-form or synonym `id` for a key that can see several namespaces. Their
  routes took it already; the client could not send it.
- **`@wip/react`:** `useTemplate(id, { namespace? })` and
  `useDocumentVersions(id, { namespace? })` pass it to the lookup, and the
  namespace is part of the query key. Both keys still start with
  `templates.detail(id)` / `documents.versions(id)`, so invalidating those
  keys still reaches them.
- **`@wip/client`:** a Registry call that expects one result
  (`addSynonym`, `removeSynonym`, `mergeEntries`, `deactivateEntry`,
  `lookupEntry`, `searchEntries`) answered with an empty body or a body
  without `results` threw a `TypeError`. It now throws `WipBulkItemError`
  with status `missing` ("The Registry returned no result").

**Action:** apps whose key can see several namespaces and that pass a
template value (not an id) to these methods or hooks can now pass
`namespace`.
