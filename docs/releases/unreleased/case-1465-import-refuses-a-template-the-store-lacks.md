---
section: action-required
cases: [1465]
---

### An import naming a template the template-store does not hold is refused with 422

`POST /api/document-store/import` resolves `template_id` at the Registry, then
asks the template-store for the template's field types, which decide how each
cell is read. When that ask found no template, the upload was accepted anyway:
every cell was converted as text, and the job wrote nothing because every row
then failed validation as `template_not_found`.

The refusal now happens on the request, with **422** and
`error_code: template_not_found`, like the route's other refusals of an
unusable file: no job is started. The code is named in the published
`error_code` list. A template the store does serve, with no
fields, still answers with no types, so its cells are read as text.

**Action:** code that imported against an id the Registry resolves but the
template-store does not hold now reads 422 and has no job to poll. It wrote
nothing before either.
