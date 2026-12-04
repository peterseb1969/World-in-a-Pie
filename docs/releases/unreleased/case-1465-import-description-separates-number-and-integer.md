---
section: fixes
cases: [1465]
---

### The import route's description separates the number rule from the integer rule

`POST /api/document-store/import` described its cell conversion as "number and
integer fields take numerals". Only a number field takes a decimal point or an
exponent *written as text*: an integer field reads digits with an optional sign
(`-42`), so `2.5` and `1e3` in a CSV cell fail its row. A sheet cell that holds
a whole number is a whole number however it shows it (`30.0` imports into an
integer field as `30`). The served description now states the two rules apart,
as does the comment beside the two patterns it describes.

What the route accepts is unchanged.
