---
section: fixes
cases: [1541]
packages: [wip-auth]
---

### An ambiguity's 409 and a bulk item's ambiguous_reference list the candidates a store's reference check lists

A value several entities bear is answered with the candidates the caller may
see. wip-auth's doors (the 409 of a single-entity door, a bulk item's
`ambiguous_reference`) counted only the bearers in namespaces the caller can
read. The stores' reference checks also listed bearers in `wip` and in
namespaces open to inbound references. wip-auth's doors now apply that same
rule: a bearer is listed when its namespace is `wip`, the caller can read it,
or it accepts references from every writer (`inbound_references: open`, not
locked for deletion). `docs/api-conventions.md` defines this once
("Ambiguity Candidates Are the Visible Bearers"), and `wip://conventions`
states it.

A caller sees this only where a bearer sits in `wip` or an inbound-open
namespace it cannot read. Such an ambiguity used to answer 404 (or, in a bulk
item, a miss) when no readable bearer remained. It now answers 409 or
`ambiguous_reference`, listing those bearers. A listed candidate still answers
404 when fetched by its id: a door that fetches an entity needs read on its
namespace.

**Action:** none. A client that treated such a 404 as "not found" now gets
the candidates and can pick one.
