---
section: action-required
cases: [1505]
---

### A namespace record left with the retired `deleted` marker grants nothing, an administrator included

Namespace listings already skipped a record whose status is `deleted` — the
soft-delete marker a write path retired in favour of journal-based deletion,
which removes the record instead of marking it. The per-namespace permission
answer did not: it refused only `locked`, so such a record stayed admin for a
platform administrator who named it, while no listing named it at all. It now
refuses both statuses alike, at the Registry's grant doors and at its entry and
search doors, and `GET /api/registry/namespaces/{prefix}` answers 404 for the
record: like the listings, it names no namespace.

**Action:** only if such a record is on your install — no namespace route writes
`deleted`: it comes from the retired path, or from restoring an archive that path
made. Those two routes gate on the administrator group rather than on the
per-namespace answer, so the record is still cleanable:
`PUT /api/registry/namespaces/{prefix}` with
`{"deletion_mode": "full", "confirm_enable_deletion": true}`, then
`DELETE /api/registry/namespaces/{prefix}`.
