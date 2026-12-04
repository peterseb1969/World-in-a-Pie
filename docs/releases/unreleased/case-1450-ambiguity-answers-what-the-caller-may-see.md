---
section: fixes
cases: [1450]
packages: [wip-auth]
---

### An ambiguity tells the caller only what it may see, and the contracts now say so

A value several entities bear is answered as ambiguous, naming the candidates visible to the caller (in `wip`, in a namespace it can read, or in one open to inbound references); when none is visible the answer is a miss, exactly what a value no entity bears gets. The rule was only in the code: `docs/api-conventions.md`, the MCP server's `wip://conventions` resource, and the `resolve_or_404` and `resolve_bulk_ids` docstrings said an ambiguity names its candidates without saying which ones it may not name. They state it now, and both bulk resolve doors log the miss an all-hidden ambiguity leaves — until now that miss left no trace for an operator tracing an under-registered value.

Where a store narrows an ambiguity to what the writer may reference, its answer is now worded from what it lists: `matches several documents` and `names several templates` stayed on an answer listing one candidate, which told the writer more than the list was allowed to. A business-key reference gates its matches like any other candidate list and, when the gate refuses all of them, the key reads as one that matched nothing. A Def-Store 409 that lists no candidates — current Def-Store always lists them, so this is a responder from before that — is now refused as a terminology that does not exist rather than passed through with Def-Store's own message, which is written for the service key and can name vocabularies the writer may not see.

A refused bulk item echoes the identifiers as its writer submitted them, at any depth of the answer. That echo reached one thing it should not have: the candidate list an ambiguity carries under `details`, whose rows are the Registry's answer about entities other than the one this item named. Where a candidate's canonical id equalled an id the item itself carried, the candidate came back in the item's submitted spelling, so the list no longer matched what the Registry had reported. Candidate rows now keep the ids as the Registry answered them; the rest of the answer, `details.errors[].message` included, is still echoed as submitted.
