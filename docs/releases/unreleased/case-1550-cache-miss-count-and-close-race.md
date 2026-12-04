---
section: fixes
cases: [1550]
---

### Document-store's template cache counts a miss once

Document-store's `GET /debug/cache` counted every template lookup the cache
could not answer twice, so `template_cache_misses` read high and the hit rate
low. Each miss now counts once.

**Action:** none.

### An ensure running when reporting closes a namespace no longer reopens the cache

When reporting-sync closes a namespace whose deletion has begun, it drops the
namespace's tables from its cache of tables already ensured, so the next sync
of each is checked and refused. A table ensure that was already running when
the close committed could put its entry back afterwards. Later syncs of that
template then skipped the check and kept writing into the closed schema until
the deletion dropped it. An ensure that sees its namespace evicted while it
runs now leaves the cache as it is. The same holds for the other evictions:
the namespace's drop and a force rebuild.

**Action:** none.
