---
section: fixes
cases: [1573]
---

### Gate and door texts now say what the code does

No rule, status or value changed; these texts stated an older, unconditional
form of rules the platform already qualifies.

- **"Open accepts any writer" carries the lock again.** The served
  `wip://conventions` inbound gate, the `create_namespace` and
  `upsert_namespace` tool descriptions, `docs/api-conventions.md` and
  `docs/WIP_PoNIFs.md` §9 said `inbound_references: open` accepts any writer
  with no exception, though a namespace locked for deletion is open to no one.
  Each now names the condition, as the Registry's models already did.
- **The hidden-entity door lists are the rule.** `wip://conventions` split the
  two groups "by what the identifier is for", which mispredicts a door such as
  def-store `/terms/search`, whose `terminology` filter only selects yet is
  checked by the read rule. The text now says the lists are the rule, and adds
  `/terms/search`'s `terminology` filter to the read group.
- **A filter answers 404 only when it resolves the identifier in a namespace.**
  A bare UUID with no namespace context passes a selecting door unchecked — and
  matches nothing, as an unknown UUID does — so the served conventions,
  `wip://ponifs` §9, `docs/WIP_PoNIFs.md` §9 and `docs/api-conventions.md` now
  say a filter that resolves the identifier in a namespace (an `NS:VALUE`, or
  an id with `?namespace=` or a single-namespace key) answers 404, where before
  they said filtering by a carried template answered 404 unconditionally.
- **The door-miss log sizes the miss to the Registry's list.** When an
  ambiguity is hidden from the caller, `wip-auth`'s door-miss log said "every
  entity bearing it is hidden", though the candidate list covers only the
  namespace searched. It now reads "every bearer the Registry listed is hidden
  from the caller", as the truncated-list branch already did; the unreleased
  case-1434 note's "stricter rule" line points to the `wip://conventions` lists
  instead.

**Action:** none.
