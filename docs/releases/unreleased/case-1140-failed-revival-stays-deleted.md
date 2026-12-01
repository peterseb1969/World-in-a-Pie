---
section: fixes
cases: [1140, 1423]
---

### A revival whose write fails leaves the document deleted

When a new version's insert fails, document-store gives the document its
active version back. A write to a deleted document's identity (a revival)
went through the same repair, and the row it "gave back" was the deleted
head: the document came back to life while the caller was told the write
failed, and the Registry entry the revival had recorded stayed revived.
The repair now gives an active version back only to a document this write
took one from, and puts back only the stamps this write took off the row it
reactivates. A failed revival therefore leaves the document deleted and its
Registry entry retired, on the single-document and bulk paths alike. What it
leaves on the deleted head is the failed attempt's own updated_at /
updated_by: those are not restored to the delete's (the free-text note is),
and this is accepted — the row is deleted either way, and its stamps report
the write that last ran on it.
