---
section: fixes
cases: [1587]
---

### Reporting: parity counts only the templates whose documents reach it

A shared template whose documents never reach reporting — `reporting.sync_enabled: false`, or a `sync_strategy` of `disabled` — was folded into the row of whichever template already held its table. Two wrong readings followed. A syncing owned template's expected count grew by documents that are never written, so the check reported a `count_mismatch` no batch sync can close. And a syncing shared template sharing a table with a non-syncing one was folded into the non-syncing row and then skipped, so its documents were never checked.

Parity now groups only the templates whose documents reach reporting. A non-syncing template is a row of its own, so it lands in `templates_skipped_sync_disabled` instead of being folded into a count it cannot contribute to.

- **Action:** none. A `count_mismatch` a namespace reported before this while using a non-syncing shared template no longer does; re-run the check to see the corrected answer.