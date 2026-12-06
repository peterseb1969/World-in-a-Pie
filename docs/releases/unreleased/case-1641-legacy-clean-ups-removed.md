---
section: operational
cases: [1641]
---

### Four clean-ups of data older builds stored are removed

- **reporting-sync no longer drops the retired `extensible` column** from a
  namespace's `terminologies` table. A table created before the field was
  retired keeps the column. Nothing writes it, and an operator can drop it
  with `ALTER TABLE "<namespace>"."terminologies" DROP COLUMN "extensible"`.
- **A merge restore compares `extensible` like any other field.**
  `python -m wip_toolkit.convert_archive` now removes the field from a v2.1.0
  archive's terminologies, so a converted archive does not carry it. A target
  whose terminologies still store it (an install that never ran a build
  between 2026-11-09 and 2026-12-05, which removed it at startup) shows it as
  a difference; remove it there with
  `db.terminologies.updateMany({}, {$unset: {extensible: ""}})` in def-store's
  database (`wip_def_store` by default).
- **wip-deploy no longer drops a `wip` grant from a saved state file at
  load.** Only a state file of an older format, which wip-deploy refuses to
  load, can carry one from a deployer that allowed it. A state file edited by
  hand to add it is refused on load (`failed to deserialize`), like any other
  invalid spec.
- **The Registry requires `namespace_id` on every namespace it loads.** Every
  namespace the Registry has created since namespace ids exist holds one. A
  namespace stored without one, which only a v2.1.0 install has and which
  CASE-1616 already gives no upgrade path, is not read, and a backup no longer
  has its own refusal for it.

**Action:** none for an install that ran current builds. The commands above
remove leftovers by hand.
