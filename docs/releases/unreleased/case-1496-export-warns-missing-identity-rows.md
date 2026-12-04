---
section: fixes
cases: [1496]
packages: [wip-toolkit]
---

### `wip export` says when the Registry has no identity row for something it archived

An entity whose Registry entry the export could not read used to drop out of the
archive's identity rows quietly. The Registry answers `not_found` both for an id
it never held and for an id in a namespace the caller cannot read, and a
namespace locked for deletion reads that way to every key — so an export racing
a namespace delete wrote an archive without those rows, and a restore of it
leaves those entities resolving by neither their canonical ids nor their
synonyms. The export now counts them and prints one warning naming how many and
the first id. An id refused for want of admin still raises, as before.
