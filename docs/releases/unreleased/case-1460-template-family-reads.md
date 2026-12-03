---
section: fixes
cases: [1460]
---

### A template's children, descendants and dependents are shown only as far as the caller can read

`GET /api/template-store/templates/{id}/children`, `/descendants` and
`/dependencies` checked read on the template asked about, then answered from
every namespace. A key that could read a shared template, such as one in `wip`,
was therefore given every template in other namespaces that extends it: its
namespace, value, label and full field schema from `/children` and
`/descendants`, and its name from `/dependencies`. This held for as long as
these routes have existed. Documents were not exposed.

- **`/children` and `/descendants`** return only templates in namespaces the
  caller can read, judged per namespace as the template asked about is, so
  an archived namespace the caller reads is included. A readable template
  below one the caller cannot read is still listed.
- **`/descendants`** lists each template once, at its latest version, as
  `/children` does. It used to list one entry per version row.
- **`/dependencies`** names a child template only to a caller who can read
  its namespace. It gives the counts a deactivation is judged by (every
  namespace) only to a caller who may deactivate the template, which needs
  write on its namespace: such a caller can see a child counted that is not
  named. Anyone else gets the dependents in the namespaces they can read:
  child templates named and counted, and documents counted, each namespace
  taken by `can_read` — the judgement the names get, not the accessible-
  namespaces list on its own (CASE-1471). `can_deactivate` is then `false`.
  A new field, `counts_scope` (`"all"` or `"readable"`), says which counts a
  caller got.
- Deactivating or deleting a template is still refused while any template
  extends it, whether or not the caller can see that template.

**Action:** none. A client that reads `/dependencies` with a read-only key
should check `counts_scope` before treating the counts as the totals.
