---
section: action-required
cases: [1616]
---

### The Registry no longer fills in key read grants, ID prefixes or attachment fields at startup

Four startup passes are removed. Each one fixed up records stored before a rule; the Registry's writers set these fields today. A record stored without them now stays as it is:

- **A runtime key with no read grant** on a namespace its `namespaces` list names reads nothing there: the namespace answers 404. Keys from the install's key file are unaffected: the import writes their grants.
- **A namespace or reservation without `id_prefixes`** does not hold its `prefixed` ID prefixes, so another one can take the same prefix and mint the same IDs. Two that already share a prefix are no longer named in the log.
- **An attachment still carrying `strip_prefix`, `preserve_prefix_subpaths` or `redirect_bare_path`** keeps them unused, and a backup leaves them out.

**Action:** a v2.1.0 install does not upgrade in place. Its runtime keys read through their `namespaces` list, not through grants, and its namespaces with a `prefixed` `id_config` hold no `id_prefixes`. Install this release fresh, bring its namespaces over in archives converted with `python -m wip_toolkit.convert_archive`, and create its keys again.
