---
section: fixes
cases: [1472]
---

### A bulk `/validate` confirms a non-UUID canonical id once per request

Items that name a terminology by a canonical id with no `namespace` are taken
only once the Registry has confirmed the identifier as a terminology's id —
one uncached lookup, and the bulk door paid it for every item: three items
naming one such id asked three times. The answer is now held for the request,
so each identifier is confirmed once. The answers are the same, and an outage
is not an answer: a Registry that does not answer is still refused, 503, and
the next request asks again.

**Action:** none.
