---
section: fixes
cases: [1452]
packages: [wip-auth]
---

### Two texts about the sync_strategy spread now say what they cover

- **The failed-spread warning no longer claims the whole spread failed.** The
  spread is two writes: it aligns the sibling versions that carry a reporting
  config, then gives the strategy to the versions that carry none. A failure in
  the second used to leave the first already stored while the warning still read
  "could not be propagated to its other versions". It now says the strategy
  "may not have reached all of its other versions" and that some may still
  disagree, which holds whether the spread got partway or nowhere. What the
  warning names — the template, the version holding the strategy, the store error
  behind it, and the later write that realigns them — is unchanged, as is where
  it sits on the item.
- **`warnings` on a template bulk item is documented for what an item carries.**
  The published description named only the revive case the Registry reports. A
  template item has also carried the two strategy warnings above ever since the
  spread became best-effort: the versions the failure left behind, and the ones an
  idempotent repair aligned. The description now accounts for all three, and the
  template-store spec is regenerated from it.

**Action:** none. No field, status or error code changes; only the wording of one
warning and of one published description.
