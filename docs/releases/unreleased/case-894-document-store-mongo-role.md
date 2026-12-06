---
section: operational
cases: [894]
---

### document-store's MongoDB user may no longer write anywhere in other services' databases

document-store's MongoDB user had `readWrite` on all four databases, because
backup reads other services' rows and restore writes them raw. It now has
`readWrite` on its own database only, plus a role
(`wip-document-store-collections`) with exactly what backup and restore use
elsewhere:

- `find`, `insert`, `update` on `wip_def_store.terminologies` and `terms`;
- `find`, `insert` on `wip_def_store.term_relations`,
  `wip_template_store.templates`, `wip_registry.registry_entries` and
  `composite_key_claims`;
- `find`, `update` on `wip_registry.namespaces`.

It can no longer remove or drop anything outside its own database, or touch
any other collection there (API keys, grants and reservations included).

**Action:** none. The next apply re-renders the users and restarts MongoDB,
which briefly interrupts every service, as any change to the MongoDB users
does.
