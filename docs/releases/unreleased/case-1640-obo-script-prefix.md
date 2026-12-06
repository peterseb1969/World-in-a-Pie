---
section: fixes
cases: [1640]
---

### `scripts/import_obo_graph.py` detects the term prefix by the endpoint's rule

Without `--prefix-filter`, the OBO import script took the term prefix from the
graph id's file name, upper-cased. A slim (`goslim_generic.json`, whose terms
are `GO_`) or a mixed-case ontology (`ncbitaxon.json`, terms `NCBITaxon_`)
then matched no node: the script imported no term, into a terminology named
after the file (`GOSLIM_GENERIC`) when `--terminology-value` was not given.

It now picks the prefix as `POST /api/def-store/import-export/import-ontology`
does: among the prefixes the CLASS nodes carry, the one the file name names
(compared without case, kept in the nodes' spelling), else the most frequent.
A run whose prefix matches no node (a wrong `--prefix-filter`) stops with an
error before creating anything, as the endpoint refuses it.

**Action:** none. A terminology an earlier run created under the file's name
holds no terms; delete it if it is not wanted.
