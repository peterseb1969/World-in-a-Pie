---
section: action-required
cases: [1618]
packages: [wip-client]
---

### `resume-delete` no longer builds a journal for a namespace locked without one, and takes no `force`

A namespace deletion stores its journal before it locks the namespace, and
stamps the lock with the journal's id: a deletion this release starts leaves
a journal for its lock. `POST /api/registry/namespaces/{prefix}/resume-delete`
no longer builds a journal for a namespace locked with none, or stamps one: it
answers 404 when no unfinished deletion journal of the name exists. Its
`force` parameter and its 400 answer are gone, and `@wip/client`'s
`resumeDeletion(prefix)` takes no options.

**Action:** before upgrading the Registry, run `resume-delete` on the release
that locked it for any namespace still `locked` with no deletion journal (a
deletion an earlier release started and that stopped before storing one).
Otherwise it stays locked.
