---
section: operational
cases: [1613]
---

### def-store no longer removes a stored `extensible` field or the old term sort index

def-store's startup no longer removes the retired `extensible` field from
stored terminologies, or drops the `ns_terminology_sort_idx` index older
builds made on terms. A stored `extensible` is ignored. The old index is
not used by any query; it costs a little on every term write, and an
operator can drop it with `db.terms.dropIndex("ns_terminology_sort_idx")`.
The `def_store_migrations` collection that recorded the removed passes is
no longer read and can be dropped.
