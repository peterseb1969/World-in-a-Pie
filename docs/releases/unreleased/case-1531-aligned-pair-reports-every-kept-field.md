---
section: fixes
cases: [1531]
---

### A merge with `align_templates` reports every field a mapped template version keeps from the target

A template version mapped onto a target version keeps the target's copy.
Only the label, description and the other cosmetic fields were reported; a
difference the schema check allows, such as an optional field only the target
version has, was kept without a word. Every such field is now reported on the
job's log ("target's … kept") and counted in `target_wins`. Nothing new
refuses a merge. References are compared as alignment maps them, so the
version number and another install's template ids are not reported.
