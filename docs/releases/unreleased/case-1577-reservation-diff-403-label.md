---
section: fixes
cases: [1577]
---

### The 403 for a changed reservation no longer calls the quoted config the stored one

An upsert from a caller outside the platform admin groups answers 403 when a
setting differs from the namespace's reservation. For `id_config` the message
used to add "as this namespace stores it" whenever the namespace existed. But
when the reservation was changed after its namespace was created to mint
different ids, the quoted config is the reservation's, not the stored one. The
phrase now appears only when the reservation mints the same ids as the stored
config — then the quoted config is the stored one — and otherwise the message
quotes the reservation as itself. The refusal itself is unchanged: same 403,
same field it names, same advice to omit it.