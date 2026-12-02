---
section: fixes
cases: [1425]
packages: [wip-auth]
---

### What a `wip-services` key may read now names the door it is talking about

The platform's papers described a privileged key's reach two ways, and neither
said which door it meant. The guide said a key in `wip-admins` or
`wip-services` "has access across all namespaces"; the reference policy and
this release's note on the inbound gate said a service key reads only what its
grants give it. Both held — of different doors. One sentence now covers it, in
the guide, in the two libraries' notes and in the Registry's own text:

- **`wip-admins`** is admin on every namespace at every door, one locked for
  deletion excepted.
- **`wip-services`** is unrestricted at the Registry's resolution and search
  doors — an entry or synonym read by id or key, and the Registry's own
  search — where a service resolves records belonging to other namespaces and
  forwards no user identity of its own. Everywhere else it reaches only what
  its grants give it, like any other key: that is every store's per-namespace
  read and write check, and the Registry's grant and `/my` doors.

**Action:** none for the doors, which behaved this way before and behave the
same now — nothing here widened or tightened access. If you run a service
against namespaces beyond its own, check that its key holds a grant on each:
`wip-services` alone never gave it that data, whatever the guide implied.
