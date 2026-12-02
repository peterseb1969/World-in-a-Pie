---
section: fixes
---

### A backfill that is still writing rows keeps saying "still syncing"

A definitions sweep whose listing stops part-way counts as a failed attempt, and
after five of them the startup backfill released its claim on the tables it was
filling. `GET /api/reporting-sync/parity` landing in the backoff then counted the
rows the sweep had not reached yet, proved `terms_mismatch` and answered `failed` —
the verdict a restore answers with
`POST /api/reporting-sync/sync/batch?namespace=<ns>&force=true`, which drops every
in-scope template's tables before rebuilding them, underneath the sync that is
still writing them. Five short listings had been read as proof of an outage, but an
attempt that got through more of the corpus than the one before it had written rows:
those tables were half full because the sweep was still filling them.

The bound now counts attempts that made no progress, not attempts that failed. An
attempt that reached more rows than any earlier one restarts the count, so a
backfill that is advancing keeps its claim for as long as it advances and parity
answers `unverified` with `sync_running` while it does. A source that will not
answer, or a listing stuck at the same page on every attempt, still ends the claim
after five attempts: retrying will not heal either of those, and the instance-wide
scope they would otherwise hold silences every namespace's parity check for the life
of the fault. Retrying continues in both cases, as before, and when the fault
clears and rows land again the claim returns.

No action needed. A script that branches on `verdict` may see `unverified` where it
used to see `failed` during a slow start; `unverified` is the accurate answer there,
and the re-trigger it advises is the plain one, not `force=true`.
