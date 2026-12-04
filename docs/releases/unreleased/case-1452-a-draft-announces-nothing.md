---
section: fixes
cases: [1452]
---

### A draft template's reporting change stops announcing itself

`reporting.sync_strategy` is one value per template, so a write that sets it also
spreads it to the template's other versions, and the write announces the change
with one `TEMPLATE_UPDATED`. Three paths run that spread: a new version, the no-op
repair that realigns versions an earlier failed spread left disagreeing, and a
reporting-only change applied in place. The first two publish only for a template
that is not a draft, as every other draft write does. The third published
whatever the template's status was, so a draft — a schema its owner has not
activated and no consumer serves — announced an update on the same footing as a
live template.

An in-place reporting change on a draft now publishes nothing. The write itself is
unchanged: it lands, answers `updated`, and carries the same warnings. Activation
stays the event that brings a draft to attention, and it already publishes
`TEMPLATE_ACTIVATED`.
