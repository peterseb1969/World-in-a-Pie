---
section: fixes
cases: [1632]
---

### OBO import without parameters imports the ontology its file names, not the largest prefix in it

An OBO Graph JSON import with no `terminology_value` / `prefix_filter` picked the prefix most of the file's classes carry. A full ontology release carries its import closure, which can outnumber its own classes: `pato.json` has 3230 GO classes and 2931 PATO. Importing it filled an existing GO terminology with PATO's GO closure and imported no PATO term. When the graph id's file name names a prefix the nodes carry (compared without case, so `ncbitaxon.json` finds `NCBITaxon`), that prefix is now used. A file whose name names none of its prefixes (a slim such as `goslim_generic.json`) still takes the majority.

**Action:** none. A terminology filled this way keeps the terms it got; import the ontology again to get its own terms.
