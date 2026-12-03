---
section: fixes
cases: [1470]
---

### The reporting-sync schema-lock texts say how far the grant timeout reaches

Five claims about the per-schema advisory lock — in the CASE-1387 note,
`_GRANT_LOCK_TIMEOUT`'s comment, `_grant_reader_on`'s docstring and a test
docstring — said more than the code gives. No behaviour changed.

- **The CASE-1387 note's list of untimed holders was incomplete.** Four steps
  take that lock with no timeout: the close, the drop, the grant step of a scoped
  read, and the ensure of a namespace whose schema is missing. The note named the
  startup close, the scoped read's grant step and the ensure behind a sync event,
  and left out the close the Registry calls directly, the drop itself (the
  Registry's `DELETE /api/reporting-sync/namespace/{prefix}` and
  `POST /api/reporting-sync/maintenance/orphan-schemas`), the ensure of the
  startup pass that recreates registered views, and the ensure of a view
  registration. The note now names them. Its example was wrong for the ensure
  step: a drop counting rows leaves its schema visible, and that ensure reads the
  catalog before it takes the lock, so it waits only when the schema is missing.
- **The note's two callers before privileged SQL is served were two startup
  steps, and the window they wait in is not empty.** The gate that holds
  privileged SQL at 503 covers the SQL-read doors only: the namespace-close and
  namespace-delete calls and the orphan-schema maintenance guard on the pool
  alone, and the view registration, the batch syncs and the sync worker start with
  the pool, as does a scoped read's grant step wherever the install configures the
  role manager. A long 503 before privileged SQL is served can therefore be the
  startup pass waiting on one of those callers, or one of them waiting on the
  pass.
- **The bound read as protecting bring-up.** The comment on `_GRANT_LOCK_TIMEOUT`
  explained the bound by saying an unbounded wait "would hold up the whole
  PostgreSQL bring-up behind one deletion", and the docstring of the test that
  covers the bound said the outcome outright: "one deletion cannot hold up the
  whole PostgreSQL bring-up". The bound covers the startup reader grants only: the
  comment now names the steps that still wait on that lock with no timeout, and
  the test docstring claims only what its loop proves.
- **The note's picture of that stalled bring-up said "every endpoint 503".** With
  no pool the SQL endpoints answer 503, but `/health` answers 200 degraded
  whenever NATS is connected and `/status` 200 with `connected_to_postgres`
  false: the stall does not show at the health probe.
- **One wait per schema.** `_grant_reader_on` said the transaction "waits at most
  _GRANT_LOCK_TIMEOUT", while the sentences below it already said `SET LOCAL`
  covers every statement in it. Each of those statements gets its own bound, so
  one schema's grant transaction can wait that long on its advisory lock, on the
  catalog read and on each `GRANT`. The CASE-1387 note's "at most 10 seconds for
  one schema's lock" read the same way and now says what is bounded.

**Action:** none. No timeout, refusal or report changed; the warning a skipped
schema produces is worded as before.
