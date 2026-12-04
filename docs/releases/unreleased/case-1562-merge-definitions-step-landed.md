---
section: fixes
cases: [1562]
---

### A merge that fails partway through its definitions names them as written

A merge's definitions step adds terms and other definitions in batches,
extends term names, retires terms and recounts terminologies, one update per
row. When a later batch or update failed after an earlier one had landed, the
job reported a plain failure, while the definitions that landed stayed in the
live namespace. The step is now recorded by the rows it lands, as the
documents step is: such a failure reports `merge_partial` and names the
definitions in `details.written`. A definitions step whose updates changed no
row is not named.
