---
section: action-required
cases: [1616]
---

### The Registry no longer gives namespaces stored before namespace ids their id

The Registry's startup pass that gave namespaces and reservations stored without a `namespace_id` their id, and deleted orphaned grants that had none, is removed. Every namespace the Registry creates gets an id, and every reservation it writes holds one, except a reservation from the install's file of a namespace that does not exist, which holds none by design.

A namespace stored without an id is not read: the Registry requires the id on every namespace it loads, so a request that loads such a namespace fails (CASE-1641). An orphaned grant without an id is no longer deleted. It stays orphaned and gives nothing until it is activated (`POST /api/registry/namespaces/{prefix}/grants/activate`) or granted again.

**Action:** a v2.1.0 install does not upgrade in place: every namespace it stores has no id. Install this release fresh, and bring its data over in archives converted with `python -m wip_toolkit.convert_archive`, which gives each namespace an id.
