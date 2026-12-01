---
section: action-required
cases: [1410]
packages: [wip-toolkit]
---

### An integrity scan that could not check everything answers 200, and its findings are no longer lost

`docs/api-conventions.md` now states which answer travels on which status: a
request that was refused — nothing written, nothing checked — answers 4xx or
**503**, while a check that ran but could not look at part of what it covers
answers **200** with `status: "incomplete"` and the unchecked parts named in the
body.

Template-Store's scan used the first shape for the second situation: when
def-store did not answer, it put its verdict in the body and its status at 503.
Every reader that treats a non-200 as "did not answer" dropped the findings with
it — reporting-sync listed template-store in `services_unavailable` and showed
none of the orphans it had found, so `wip-toolkit status --integrity` reported
an outage instead of the problems the scan had actually found. The scan now
answers 200 with its findings, its `checks_skipped`, and `status: "incomplete"`
— the word both stores use for this, which retires `unknown`.

Reporting-sync folds a store's verdict whatever status it arrives on, so the fix
holds in both directions and against a store mid-upgrade, and
`services_unavailable` now means only that nothing readable came back: a 200
whose body carries no verdict is no longer read as a clean scan.
`wip-toolkit status --integrity` refuses an `ok` from an answer that does not
carry the lists naming what went unchecked.

**Action:** scripts that call `GET /api/template-store/health/integrity` and
branch on the HTTP status, or on `status: "unknown"`, must read the body
instead: the answer is 200, and `status` with `summary.checks_skipped` say
whether the scan was complete.
