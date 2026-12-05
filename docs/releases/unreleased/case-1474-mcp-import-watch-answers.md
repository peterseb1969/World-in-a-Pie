---
section: fixes
cases: [1474]
---

### MCP `import_documents_csv`: a failed watch always names its job, and the watch runs on the clock

- **A failed watch hands back the job id in every case.** The tool watches the
  job it just started by polling it. When that poll failed, the id came back
  only on a read or write timeout: a connect timeout, a pool timeout or an
  error answer from the job route dropped it, and the connect answer —
  "nothing was sent and the request did not run" — left an agent to read that
  as the import. The id and `get_backup_job('<id>')` now follow the error
  however the poll failed, with a line saying that this call's watch failed and
  that the import was submitted before it and does not depend on it. The error
  helper itself is unchanged, so an answer it builds on its own reads as
  before.
- **The four-minute watch counts wall clock.** It added two seconds per poll and
  never counted how long a poll took to answer, so a slow job route could carry
  the watch past the host's tool-call limit (about five minutes). The watch now
  runs on a deadline set once, when it starts — after the job is submitted, the
  template lookup, the preview and the submit having come before it, each
  bounded by the client's timeout. A slow poll shortens the
  watch by what it took instead of adding to it; when the deadline passes, the
  last wait and its poll can still finish after it. A long file is still not
  refused, and the import keeps running as a job whichever way the watch ends.
- **A timeout before the submit says a retry is safe.** A read or write timeout
  in the template lookup or the file preview carried the general timeout answer,
  which warns "do not retry it before checking what it did" — but those two
  calls write nothing and submit no job, so there is nothing to check. That
  answer now says the lookup or preview timed out, that no import was submitted,
  and that calling again is safe. A connect or pool timeout there keeps
  answering that WIP was not reached and nothing was sent, and a timeout
  submitting the job keeps pointing at the namespace's job list.
