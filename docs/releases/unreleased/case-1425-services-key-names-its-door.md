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
  consult no namespace. That is where a service resolves and maintains records
  belonging to other namespaces while it forwards no user identity of its own. Everywhere else it reaches only what
  its grants give it, like any other key: that is every store's per-namespace
  read and write check, and the Registry's grant and `/my` doors.

**Action:** none for the doors, which behaved this way before and behave the
same now — nothing here widened or tightened access. The sentence that needed
correcting was wrong in both directions: `wip-services` alone did give a key
write access to entries and synonyms in namespaces it holds no grant on, and
it still does not reach another namespace's stored documents without one.
Audit a service key by the doors it calls, not by the group name alone.
