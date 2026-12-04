---
section: fixes
cases: [1499]
---

### A terminology reference that resolves to nothing says where it was searched

**document-store:** a `terminology_ref` given as `ns:VALUE` is resolved in the
namespace it names. When nothing was found there, the refusal named the
document's own namespace instead — `Terminology 'other:COUNTRY' not found in
namespace 'acme'`, for a document in `acme` — pointing the reader at a namespace
that was never searched. It now names the prefix the reference carries
(`'other'`). A reference given as a canonical terminology id in UUID7 form (the
default id format) no longer names the document's namespace either: the refusal
is `Terminology '<id>' not found`. A bare value is unchanged — it is resolved in
the document's own namespace, and its message keeps naming that namespace and how
to reach another namespace's copy.

**Action:** none, unless an app matches on this message text.
