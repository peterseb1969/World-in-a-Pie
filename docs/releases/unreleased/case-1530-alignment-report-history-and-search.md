---
section: fixes
cases: [1530]
---

### A merge's alignment report agrees with itself, and says when its search stopped early

- In `template_alignment.templates[].versions[]`, `history` was true for any
  version without rows of its own, so a version in scope only because another
  version references it was reported `outcome: mapped` with `history: true`,
  and the merge's log never named it. `history` is now true exactly when
  `outcome` is `held` or `history`, and the log names every other version.
- The search that places the template versions stops after 10 000 nodes and
  takes the best assignment found by then. That stop was silent, and a search
  deep enough to reach Python's recursion limit failed the merge job. Both
  stops now set `template_alignment.search_truncated` and log a warning; the
  recursion limit leaves every version unplaced instead of failing the job.
- `docs/design/merge-template-version-alignment.md` says that the documents
  left out are every settling pass's, not checked again against the last
  pass, whose report can show the version that left a document out as
  `mapped`.
