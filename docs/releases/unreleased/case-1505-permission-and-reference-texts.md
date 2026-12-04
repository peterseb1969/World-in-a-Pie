---
section: fixes
cases: [1505]
---

### Permission and reference texts now say what the code does

No rule, status or value changed.

- **When a lock takes hold on references.** The note that introduced the rule
  said a namespace locked for deletion "is open to no one while it is being
  deleted". The gate reads the namespace's settings through a 5-second cache at
  each reader — `NAMESPACE_CACHE_TTL_SECONDS` in both stores'
  `reference_validator`, `_SETTINGS_TTL` in `wip_auth.resolve` — so the note and
  `inbound_open`'s docstring now say the lock closes new references within that
  window rather than at the moment it is written. The cache itself is unchanged.
- **"Open accepts any writer" is conditional.** `inbound_references: open` was
  still described as unconditional in the Registry's two models and in
  `schemas/registry.json`, after the locked-namespace rule had qualified it, and
  in `reference_policy`'s module docstring. Each now names the condition.
- **Where a config key's declared grants answer.** The load-time warning for a
  key that declares grants listed the Registry's sources side by side, though
  for a key the Registry loads as a config key of its own the declaration
  answers before any grant row (`_config_key_permission`), so a grant set
  through its API decides nothing. The warning and its docstring say so.
- **Who calls `check_reference`.** `reference_policy`'s module docstring said
  both stores' reference validators call it; the stores call
  `outbound_allows`, `inbound_open` and `caller_can_read`, and
  `check_reference` is the helper that offers both gates in one call.
- **Two test modules stated a removed contract.** `test_case_579.py` and
  `test_case_386.py` still described an admin passthrough as a superadmin
  short-circuit and the omitted-namespace search as unrestricted for a
  superadmin. wip-auth asks the Registry for an administrator too, and
  `NamespaceFilter` is always a `namespace $in` list.

**Action:** none.
