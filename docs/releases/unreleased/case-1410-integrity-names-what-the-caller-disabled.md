---
section: new
cases: [1410]
packages: [wip-client]
---

### An integrity answer now names the checks the caller switched off

The cheap scan said nothing about being cheap.
`GET /api/document-store/health/integrity?check_term_refs=false`, the same form of
the aggregate `GET /api/reporting-sync/health/integrity`, and a namespace
validation job started with `check_term_refs=false` or `check_identity=false` all
left a whole class of references unchecked and answered `status: "healthy"` with
every unchecked list empty — the same answer a scan that checked everything and
found nothing gives. The rule that a reader can tell *not asked* from *not
scanned* from *could not look* had nothing to read it from.

Document-Store's summary now carries `checks_disabled`, naming what the request
turned off by the same `<check>` names `checks_not_run` already uses
(`term_reference`, `identity_hash`), and it rides the validation job's record
(`result.summary.checks_disabled`) — the only copy a reader has weeks later.
Reporting-Sync's aggregate mirrors what its stores report in `checks_disabled`.
`healthy` with `checks_disabled: ["term_reference"]` now reads: nothing was found
among what this run looked at, and term references were not among it.

**Action:** none required. What the caller declined is not a finding: no verdict
changes, and `checks_disabled` never appears in `services_incomplete` or
`services_truncated`, which keep their meanings. A monitor or script that judged a
scan by `status` alone can now ask how far it reached — and a store that predates
this simply omits the field, as it omits `services_truncated`.
