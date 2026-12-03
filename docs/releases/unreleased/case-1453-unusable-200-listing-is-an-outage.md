---
section: fixes
cases: [1453]
---

### A batch sync reads a 200 whose body is not a listing as an outage, not as nothing there

Reporting-sync asks the stores for listings: a template's active versions,
the template listing it starts jobs from, and a page of documents. It checked
the status code and then read `items` out of the body, so an answer that was
**200** but not a listing — an error envelope, a proxy's HTML page, a
truncated body — read as *empty*:

- a body without `items` on the active-versions lookup answered "no active
  version", the exact reading CASE-1420 separated from an outage; a force run
  skipped its drop and completed saying the template had none;
- a body without `items` in the middle of the template listing ended the walk
  there, and the run started the jobs it had and reported that as everything;
- a body without `items` or `total` on the documents probe answered *zero
  documents* — and a force run that believes it **drops the template's
  tables** and completes as `ensured empty`.

A body that was not JSON at all was worse than silent: it escaped as its
decode error, and the job failed with `Expecting value: line 1 column 1`,
naming neither the store nor the question.

Such an answer is now the outage it is. The job fails before anything is
dropped or reported, naming the store, what was asked and what the body
lacked: `Document Store's listing of documents of template <X> answered 200
with an unusable body: no items list`. A well-formed listing is unchanged,
including an honest empty one (`{"items": [], "total": 0}`), which still syncs
as no documents.

**Action:** none required to upgrade. A batch sync job that now fails with
`answered 200 with an unusable body` met a store that returned something other
than its listing (a proxy page, an error envelope): fix that, then re-run the
job. Jobs that previously completed on such an answer may have synced nothing —
or, when forced, dropped a template's tables — so re-check what they reported.
