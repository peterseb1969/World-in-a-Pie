---
section: fixes
cases: [1490]
---

### A quality-audit baseline re-pin keeps each dimension's note

`scripts/quality-audit-report.py --update-baseline` rebuilt `baseline.json` from
counts alone, so the re-pin path — `./scripts/quality-audit.sh
--update-baseline` — deleted the `note` key beside a pin. That note is the
record of when and how the pin was measured and what it was before; nothing else
in the repo holds it. Notes now carry through the re-pin alongside the new
count. A note carried over still describes the pin it replaced, so the run names
on stderr the dimensions whose note came through unchanged, for whoever re-pinned
to revise. A dimension with no note gains none.

**Action:** none required. An operator re-pinning should read the dimensions the
run lists and update any note that no longer holds.
