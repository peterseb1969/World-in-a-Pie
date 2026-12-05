---
section: action-required
cases: [1616]
---

### The Registry no longer gives namespaces stored before namespace ids their id

The Registry's startup pass that gave namespaces and reservations stored without a `namespace_id` their id, and deleted orphaned grants that had none, is removed. Every namespace the Registry creates gets an id, and every reservation it writes holds one, except a reservation from the install's file of a namespace that does not exist, which holds none by design.

A namespace stored without an id keeps none: a namespace backup of it is refused (`has no namespace_id`). An orphaned grant without an id is no longer deleted. It stays orphaned and gives nothing until it is activated (`POST /api/registry/namespaces/{prefix}/grants/activate`) or granted again.

**Action:** a v2.1.0 install does not upgrade in place: every namespace it stores has no id. Install this release fresh, and bring its data over in archives converted with `python -m wip_toolkit.convert_archive`, which gives each namespace an id.
