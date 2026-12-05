---
section: action-required
cases: [1623]
packages: [wip-auth, wip-client]
---

### A namespace record with `status: "deleted"` no longer loads

`deleted` was the status of the soft-delete path that journal-based deletion replaced; no namespace route has written it since. The Registry's namespace model no longer accepts it: the status is `active`, `archived` or `locked`. A record still carrying `deleted` fails to load: a request naming that namespace answers 500, and the Registry's startup passes that read every namespace (the ID-prefix check on every start; the runtime-key grant backfill while it has not completed) log a failure and stop. Namespace listings no longer read such a record. The handling CASE-1505 added for such records (they granted nothing, an administrator included) goes with it.

`@wip/client`'s `Namespace.status` type drops `'deleted'` to match. Code that compares a namespace's status with `'deleted'` no longer compiles; that branch could not run.

**Action:** before upgrading, count such records in the Registry's database: `db.namespaces.countDocuments({status: "deleted"})`. If any exist, delete each namespace on the release you run now (`PUT /api/registry/namespaces/{prefix}` with `{"deletion_mode": "full", "confirm_enable_deletion": true}`, then `DELETE /api/registry/namespaces/{prefix}`), or, if that release refuses it, remove the record from the `namespaces` collection.
