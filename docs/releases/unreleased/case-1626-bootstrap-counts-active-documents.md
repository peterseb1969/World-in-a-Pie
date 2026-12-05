---
section: fixes
cases: [1626]
---

### The bootstrap gate template counts only active documents

The bootstrap server template (`apps/templates/bootstrap/`) listed documents
without a status filter when it looked for the bootstrap record and when it
checked whether a namespace already holds data. The listing then returns
soft-deleted documents and every superseded version too. A namespace whose
bootstrap record had been soft-deleted read as `ready`, so the gate never
offered to finish the bootstrap. A namespace whose documents had all been
deleted read as `resume_blocked`, not `incomplete`. Both listings now pass
`status=active`, and the document count in the `resume_blocked` message
counts each live document once.

**Action:** for an app created from these templates, add `&status=active` to
the two document listings in `countDocuments()` and `hasRecordDocument()`.
Templates are copied when an app is created, so existing apps keep their copy;
WIP-KB already carries the same change.
