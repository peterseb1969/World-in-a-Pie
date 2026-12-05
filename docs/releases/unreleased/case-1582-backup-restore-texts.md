---
section: fixes
cases: [1582]
---

### The archive-gone 410 names where the job's archive lives

The 410 for a job whose archive is no longer retained keyed its retention
clause on the install's storage mode: with file storage enabled, it said
archives stay in the bucket. But an archive whose bucket upload failed is kept in scratch,
and its job keeps the local backend — on a file-storage install the caller
was sent to the bucket for an archive the platform holds in scratch. The
answer now keys on the job itself: a minio-backend job names
the bucket (archives stay there until removed — a bucket lifecycle rule or a
manual removal), a local-backend job names the scratch filesystem (restore
inputs are deleted when the job finishes on an install without file storage,
and anything still in scratch is swept after the retention window). The
"Archive no longer retained" prefix is unchanged.

### A terminated import's report claims nothing about rows it cannot account for

Import counts are recorded after each batch, so rows after the last recorded
count may have been written, or failed, too. The report of a terminated
import said "the rest were not attempted" — a claim the unrecorded batch can
disprove. It now says some rows after the last count may have been written
too, or failed, and claims nothing about the remainder.

### The job's namespace field no longer says it is the URL anchor

The served description of a backup job's `namespace` field said the field is
"(the URL anchor)". A fresh restore and a merge redirected by
`target_namespace` record the target there instead, so the description drops
the parenthesis and keeps the rest. The served spec carries the corrected
text.

**Action:** none — status codes, shapes and job fields are unchanged; only
these texts changed. An app that matched on the 410's wording sees the new
clause for the job it asked about.