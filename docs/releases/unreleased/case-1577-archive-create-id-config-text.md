---
section: fixes
cases: [1577]
---

### The served namespace_id description says what an archive create still checks

The Registry upsert's `namespace_id` description said such a create takes the
body's `id_config` "without checking it against the current id_config rules".
The create does skip the field validation — it takes the archive's config as
the archive stored it — but the prefix claim still runs: a prefix another
namespace already holds is refused with 409. The served description now says
the prefixes must still be free on this install. The
`validate_id_config_write` docstring made the same claim about the
prefix-uniqueness check and now names the one path it is grandfathered on: an
existing namespace's update, which passes the old config. No decision changed
and no response changed — only the texts, and the spec regenerated from them.