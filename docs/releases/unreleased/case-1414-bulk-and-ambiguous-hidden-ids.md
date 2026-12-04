---
section: fixes
cases: [1414]
packages: [wip-auth]
---

### A hidden entity named in a bulk item, or by an ambiguous value, answers as an unknown one

Two more ways a caller could learn about an entity in a namespace it cannot read:

- **Bulk doors.** A bulk item naming a hidden entity by a qualified id (`ns:VALUE`) was answered `not_found` with the entity's canonical id, while an id naming nothing was echoed as submitted. This affected 13 bulk doors:
  - template-store: update and delete templates;
  - def-store: update and delete terminologies; update, deprecate, delete and merge terms;
  - document-store: patch and delete documents; patch, delete and reactivate files.

  A `not_found` item now names its ids as submitted, in its id fields and its error text.
- **Ambiguous values.** A value several entities of a hidden namespace bear was answered `ambiguous_reference` (409 on a single door, per item on a bulk door), listing every candidate's canonical id, namespace and the key that carried the value. Candidates hidden from the caller are now dropped (a namespace it cannot read that is neither `wip` nor open to inbound references; see the CASE-1541 note), and an ambiguity left with none answers as a miss, like a value nothing bears.

A caller who can read the namespace keeps every candidate of an ambiguity. Naming ids as submitted is not a change for hidden namespaces only: every refused item of these doors now echoes the identifiers as its writer submitted them, where it had echoed the canonical id resolution had substituted.
