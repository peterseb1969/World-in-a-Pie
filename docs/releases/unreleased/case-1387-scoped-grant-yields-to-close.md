---
section: fixes
cases: [1387]
---

### A namespace closed for its deletion is no longer re-granted to a scoped read

The deletion's close step revokes every role's `USAGE` on a namespace's schema,
and marks the schema closed so nothing grants it again. The grant step of a
scoped reporting read honoured that mark, but serialised against the close on a
different lock: a close that committed in the few statements between the grant
step's closed check and its `GRANT`s had its revoked `USAGE` put back, and the
namespace's rows were readable again until the deletion's drop step. The grant
step now takes the same per-schema advisory lock the close and the drop take,
before it checks the mark, so the two exclude each other: either the close
lands first and the grant step leaves the schema out, or the grants land first
and the close revokes them. A scoped read naming a namespace whose deletion has
begun can wait for the close or drop in progress. The reader grants
reporting-sync renews at startup take the same lock per schema, so a replica
starting during a rolling update cannot reopen a schema another replica is
closing.

The startup grants bound each lock wait inside a schema's grant transaction to
10 seconds, and run each schema in a transaction of its own, holding no other
schema's lock while it waits. One schema can therefore wait that long more than
once — on its advisory lock, on the catalog read and on the two GRANTs. A
namespace drop holds a schema's lock while it counts every table's rows, so an
unbounded wait held up reporting-sync's whole PostgreSQL bring-up behind one
deletion: no pool yet, so the SQL endpoints answered 503 and a rolling update
could time out. /health and /status kept answering through it — the first 200
degraded whenever NATS was connected, the second 200 with
connected_to_postgres false.
A schema whose grants time out waiting for a lock is now skipped and named in a
warning; the reader keeps the grants it already had there, and the next start
grants them again.

That bound covers the startup reader grants only. The four other steps that take
the same per-schema lock have no timeout: each waits as long as another holder
keeps it, and a drop holds it while it counts the namespace's rows. The steps are
the close (the Registry's namespace-close call, and the startup pass over the
namespaces the Registry is deleting, during which privileged SQL answers 503),
the drop (the Registry's namespace delete, and the orphan-schema maintenance), the
grant step of a scoped read, and the ensure step of a namespace whose schema is
missing — from a sync event or a batch sync, from the startup pass that recreates
registered views, or from a view registration.

Privileged SQL opens on the startup close pass: nothing flips that gate but the
pass completing. Two startup steps run before it does — the registered-view
ensure, which runs before the pools are stored at all, and the pass itself — so
an unbounded wait in either holds that serving up. The rest of the service is
live while that window stays open, and more of those untimed waits can run in it:
the namespace-close and namespace-delete calls and the orphan-schema maintenance
guard on the pool alone, not on the gate, and the view registration, the batch
syncs and the sync worker start with the pool, as does a scoped read's grant step
wherever the install configures the role manager. A long 503 before privileged SQL
is served therefore has more candidates than the two startup steps: the pass can
be waiting on a schema one of those callers holds, or one of them waiting on the
pass.

The ensure takes the lock only when the schema is missing — one catalog read
settles a schema that exists — so a drop that is counting rows, which leaves its
schema visible, does not stall it. What can stall it is another holder of that
schema's lock, such as a concurrent ensure that asks the Registry while it holds
it.
