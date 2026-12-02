---
section: fixes
cases: [1439]
---

### `align_templates` now reads as what it decides, wherever it is offered

The restore API's two routes, the MCP `start_restore` tool, the deployment
guide and the design docs each said *"each archive template version maps onto
the target version whose schema can take its documents"*. Nothing decides every
version: only the versions the arriving documents pin — and the versions those
name — are compared, and every other archived version is history, never judged.
A document the target already holds, or an edge `drop_unresolved_edges` left
out, writes no row and pins nothing. The same papers said files and documents
are planned *"twice"*: a pass that leaves documents out runs the held check and
the version decision again, so it is once per settling pass plus once for the
merge — at least twice, more when documents stay out.

One exception is now stated instead of smoothed over. A clash the archive wins
writes its head row only, appended as a new version on a `versioned: true`
template and replaced in place on a `versioned: false` one, and that replace is
refused — keeping the target's row — when the target changed after the merge
read it. The alignment is settled on the plan, so such a version can still read
`mapped` in `template_alignment` while its write was refused; the refusal is
tallied and warned about (`changed_meanwhile`).

**Action:** none. No behaviour changed — the writes, refusals and reports are
what they were. Apps that quote the option's description should take it from
the served spec again.
