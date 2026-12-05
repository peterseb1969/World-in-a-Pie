---
section: fixes
cases: [1574]
---

### A PATCH that refuses a reference names its rule, and the headline says what it is

`PATCH /documents` refuses the references create and migrate refuse — one that
crosses into a namespace the document's namespace may not reference, or, in an
`isolation_mode: strict` namespace, one whose namespace the Registry cannot
place — and answered the item with `details: null`. It now carries
`details.rule`, `cross_namespace` or `unresolved_reference`, as create and
migrate do. `details.violations` stays absent on a PATCH: the rule is what to
branch on.

A refusal made only of references the Registry could not place no longer reads
"Cross-namespace reference violation" — nor, in the validator's own message,
"references entities outside the … namespace". It says the namespace of the
referenced entities cannot be established. A refusal that also crosses a
forbidden namespace keeps the cross-namespace headline, as before. A reference
refusal's headline is now built in one helper, called wherever one is served:
`error_fields` (create, bulk create and the other bulk doors), migrate's re-pin
and PATCH.

`docs/api-conventions.md` said each entry of `details.violations` names its own
rule. A cross-namespace entry carries `namespace` and no rule; an unplaceable
one carries `rule: unresolved_reference`. The table now says what each entry
carries, and the `PATCH` table names `details.rule`. Branch on `error_code` and
`details.rule`, never on the refusal's message text.
