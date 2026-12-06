---
section: fixes
cases: [1642]
---

### The OBO import script adds the relation types it needs, counts what landed, and takes the install's URL

`scripts/import_obo_graph.py` created relations whose type was not in
`_ONTOLOGY_RELATIONSHIP_TYPES` without adding the type first, so the server
refused them, while its summary printed the number of relations in the file and
it exited 0. On an install whose vocabulary lacked the type, the Gene Ontology
slim `goslim_generic.json` lost its `occurs in` (`BFO:0000066`) relation that
way.

The script now adds the missing types first, as the import-ontology endpoint
does; over HTTP that needs a key with write on the `wip` namespace, and the
types it could not add are listed. Its summary counts the relations the server
accepted, with the refused ones and the edges dropped for a missing term, and it
exits 1 when any were refused or dropped.

It and `scripts/test_ontology_e2e.py` take `--api-url` (for example
`https://localhost:8444`), so an install on any host, port and scheme can be
reached; `--host` and `--via-proxy` still work.

**Action:** none. A script run that imported relations before may have lost
some: re-run it, and read its exit code.
