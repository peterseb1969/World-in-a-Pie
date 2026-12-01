---
section: fixes
cases: [1410]
---

### A restore keeps its reporting checks when reporting-sync answers and refuses

Before writing, the restore asks reporting-sync whether a target's reporting
tables are stale — the one gate that refuses a restore over tables left behind by
an earlier life of the namespace, which would shadow the restored data while
looking complete. Any answer but 200 was read as "reporting-sync is gone", and
the engine switched reporting off for the whole run. A two-namespace restore
started while PostgreSQL was still warming up met `503 PostgreSQL not connected`
on the first target — reporting-sync up, and answering — and never asked about
the second: the gate ran for neither, and nothing said so.

A refusal is now treated as an answer about one namespace. The run records that
target's reporting as unchecked, keeps asking about every other target and in
every later phase, and ends its validation phase with one warning naming each
target whose stale-schema gate did not run and why. A reporting-sync that gives
no answer at all remains the case for switching off, and is named the same way.
The verdict itself is left to the phase that owns it: a target refused at the
precondition can still come back `verified` after the documents land.
