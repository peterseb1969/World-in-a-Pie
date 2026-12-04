---
section: fixes
cases: [1465]
---

### The import route's description separates the number rule from the integer rule

`POST /api/document-store/import` described its cell conversion as "number and
integer fields take numerals". Only a number field takes a decimal point or an
exponent: an integer field reads digits with an optional sign (`-42`), so
`2.5` and `1e3` fail its row. The served description now states the two rules
apart, as does the comment beside the two patterns it describes.

What the route accepts is unchanged.
