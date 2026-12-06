---
section: fixes
cases: [1633]
---

### The URL terminology import follows redirects and answers a remote's failure as 502

`POST /api/def-store/import-export/import/url` follows up to 5 redirects, so a
URL behind a PURL or another redirect is fetched. It used to answer every
redirect with a 500.

- A remote that answers an error status, cannot be reached, or redirects more
  than 5 times is answered **502**, naming the URL. It used to be a 500.
- `format` takes `json` (WIP's terminology export format) or `csv`. Another
  value is refused with 400 before anything is fetched. It used to be fetched
  and then refused as missing a `terminology` field.
- An OBO Graph JSON body is refused with 400, pointing at `/import-ontology`.
  This route does not import ontologies: download the file and POST it to
  `/import-export/import-ontology`.

**Action:** none.
