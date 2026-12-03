---
section: fixes
cases: [1466]
packages: [wip-archive]
---

### The offline validator refuses a rule whose type is not a string

`wip_archive`'s offline document check mirrors document-store's cross-field rule
evaluation. A rule whose `type` was a list did not reach the mirror's
`invalid_rule` refusal: looking up its evaluator raised `TypeError` and the
check ended in a traceback. Any rule type that is not a string now reads as an
unknown rule type and is refused per document, as document-store's validator
refuses it. Template-store refuses such a rule when a template is written, so
reaching it needs a stored or foreign archive.

**Action:** none. A `verify` that used to crash now counts the document invalid
(`invalid_rule`) instead.
