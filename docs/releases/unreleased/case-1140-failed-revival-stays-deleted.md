---
section: fixes
cases: [1140, 1423]
---

### A failed revival gives back only what its own write took

When a new version's insert fails, document-store gives the document its
active version back. A write to a deleted document's identity (a revival)
went through the same repair, and the row it "gave back" was the deleted
head: the document came back to life while the caller was told the write
failed, and the Registry entry the revival had recorded stayed revived.
The repair now gives an active version back only to a document this write
took one from, and puts back only the stamps this write took off the row it
reactivates. A failed revival therefore leaves the document deleted and its
Registry entry retired, on the single-document and bulk paths alike, with two
conditions on that outcome:

- The retire-again is **best effort**. A reverse the Registry does not take is
  logged and left — the write is refused either way — and the next applied
  reconcile pass retires the entry, which that pass does for every entry whose
  document is deleted in the store:
  `POST /api/document-store/maintenance/reconcile-synonym-lifecycle` with
  `{"namespace": "<ns>", "dry_run": false}` — the endpoint dry-runs unless the
  body says otherwise, and needs admin on the namespace.
- Where the active version the repair gives back belongs to a **concurrent
  writer** — it held the slot, this write's duplicate-key retry retired it, and
  the retried insert then failed — the document ends up active and its entry
  stays revived, which is what the Registry should say about it.

What a failed revival leaves on the deleted head is the failed attempt's own
updated_at / updated_by: those are not restored to the delete's (its free-text
note survives) — the row is deleted either way, and its stamps report the write
that last ran on it.
