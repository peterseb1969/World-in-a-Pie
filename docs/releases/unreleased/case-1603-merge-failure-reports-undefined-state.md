---
section: fixes
cases: [1603]
---

### A failed merge says it did not complete, not that nothing was written

A merge whose write failed with a driver error partway through — a lost
connection, a timeout — reported a plain failure when no row had been
recorded yet: the job carried no account of the merge, which read as nothing
having been written, although whether rows landed is unknown. Every failure
in a merge's write phase now answers the same way: the merge did not
complete, and the state of the namespace being written is undefined — some
or all of its writes may have landed — so the merge should be run again. A
failed merge is not undone, and what is known to have landed still rides the
error: `result_kind: merge_partial`, unchanged, with `details.written`
naming per target what is known to have landed, possibly nothing. A rerun
recomputes the plan against what landed, leaves an identical copy alone, and
settles clashes under `on_clash`, whatever caused the rerun.