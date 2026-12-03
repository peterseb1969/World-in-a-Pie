---
section: fixes
cases: [1438]
---

### A template rule whose type is not a string is refused per document, not a crash

Document-store evaluates a template's cross-field rules on every write, and a
rule it cannot evaluate is refused per document with `invalid_rule`. A rule
whose `type` was a list did not reach that refusal: the lookup of its evaluator
raised `TypeError` and the request failed instead. Template-store refuses such a
rule when a template is written; the definition sent to
`POST /validation/validate-candidate` is not stored first, and reached the
crash. Any rule type that is not a string
now reads as an unknown rule type in document-store's validator and is refused
like one.
