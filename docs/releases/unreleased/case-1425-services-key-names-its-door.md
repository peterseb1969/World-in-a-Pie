---
section: fixes
cases: [1425]
packages: [wip-auth]
---

### What a `wip-services` key may reach now names the door it is talking about

The platform's papers described a privileged key's reach two ways, and neither
said which door it meant. The guide said a key in `wip-admins` or
`wip-services` "has access across all namespaces"; the reference policy and
this release's note on the inbound gate said a service key reads only what its
grants give it. Both held — of different doors. One sentence now covers it, in
the guide, in the two libraries' notes and in the Registry's own text:

- **`wip-admins`** is admin on every namespace at every door, one locked for
  deletion excepted.
- **`wip-services`** is unrestricted at the Registry's entry and synonym
  doors, read **and** write: resolving an entry or synonym by id or key and
  the Registry's own search, and — through the same flag — claiming or
  retiring a synonym at `POST /synonyms/add`, `/synonyms/remove` and
  `/synonyms/merge`, and the entry allocation and mutation routes
  (`/entries/register`, `/provision`, `/reserve`, `/activate`, `PUT` and
  `DELETE /entries`), which are gated by "holds a privileged key" alone and
  consult no namespace — on every namespace not locked for deletion, which is
  closed to them as to everyone. That is where a service resolves and maintains
  records belonging to other namespaces while it forwards no user identity of
  its own.
  Grants decide the per-namespace permission — the check each store asks the
  Registry, and the Registry's own grant doors — and there a `wip-services`
  key reaches no further than its grant rows, which an install gives the
  group none of on its own. Between the two sits a third set of doors, gated
  by group at the stores and never by namespace: reporting-sync's raw SQL
  (`POST /query`, `POST /export/csv`) runs a privileged key on the reader
  pool, which reads every namespace's tables, and reporting-sync's operator
  routes, the integrity scans (`GET /health/integrity` on document-store and
  template-store) and namespace storage-object deletion
  (`POST /api/document-store/files/storage/delete`) list the group for the
  same reason — they are the platform's own reach, not any one namespace's.

**Action:** none for the doors, which behaved this way before and behave the
same now — nothing here widened or tightened access. The sentence that needed
correcting was wrong in both directions: `wip-services` alone did give a key
write access to entries and synonyms in namespaces it holds no grant on, and a
read on every namespace's reporting tables, while a store's own per-namespace
check still needs a grant for that namespace's documents. Audit a service key
by the doors it calls, not by the group name alone; whether the group should
carry that reach is a question about those gates, which this note records but
does not settle.
