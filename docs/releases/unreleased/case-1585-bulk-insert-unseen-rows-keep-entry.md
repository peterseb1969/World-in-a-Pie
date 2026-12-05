---
section: fixes
cases: [1585]
---

### A bulk insert that broke after send keeps the entries of the rows it did not confirm

When a bulk create's insert failed with something other than a write error
(a broken connection, a step-down), the rows the store's read-back did not
show as stored were refused as plain failures, and the Registry entries the
batch minted for them were hard-deleted. The store may still have been
applying the batch when the connection broke, so a stored document could end
up with no entry, and a resend minted a second one. Those rows are now
refused saying the document may have been stored — read it before sending it
again — and their entries are kept, as rows the store could not be asked
about were already kept.
