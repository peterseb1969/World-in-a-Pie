---
section: fixes
cases: [1546]
---

### A bulk create releases the Registry entry of a row it refuses

A bulk create (two or more items) writes its plain creates and new versions in
one insert. When that insert refused a new document's row, or the row's file
reference could not be held, the item failed but the Registry entry minted for
it stayed. It then claimed the document's identity and synonyms, with no
document behind it. Such an entry is now released, as a single create already
released it.

The release is per document. One batch can carry a new document's version 1
and 2. When one of them is written, the entry stays. It also stays when a row
may still have been stored: the store could not say, or a duplicate key means
another writer holds it.

An item that repeats an earlier item of its batch unchanged was answered
`unchanged`, with a document id and version, even when that earlier item's row
was refused and nothing was stored. It now fails with that row's failure, its
message saying it repeats an item of the batch that was not written.

The 422 of `POST /documents/migrate`, `GET /documents/impact-stats` and
`GET /documents/template-facets` without `namespace` now says when it may be
left out: when the key reads one namespace or its scope implies one.
