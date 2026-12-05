---
section: action-required
cases: [1613]
---

### def-store no longer converts stored legacy term aliases, and a restore no longer converts an archive's

def-store stored a term's aliases and translations in `aliases` and
`translations` fields before the `names` model. Its startup pass that folded
those fields into `names`, and the restore step that did the same for an
archive's term rows, are removed. A term stored without `names` now loads
with no names: its aliases and translations no longer resolve, and no error
says so. A v2.1.0 install stores every term that way, and a v2.1.0 archive
carries them that way; no release has carried the conversion. The API still
accepts `aliases` and `translations` on a write and serves them.

Earlier notes in this release that say stored terms or terminologies are
converted at def-store startup describe passes this change removes.

**Action:** a v2.1.0 install does not upgrade in place: every term it stores
predates the `names` model. Install this release fresh, and bring its data
over in archives converted with `python -m wip_toolkit.convert_archive`,
which gives the terms `names`.
