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

**Action:** before upgrading an install that holds terms stored before the
`names` model (every v2.1.0 install), start its def-store once on a develop
build up to `2241e4db`, which converts them, and take a new backup there.
