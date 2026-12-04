---
section: fixes
cases: [1416]
packages: [wip-auth]
---

### An entry merged into another claims nothing, through every path, and its identity moves with the survivor

When the Registry merges entry D into P, D is left with an empty key hash (it
claims nothing) and P holds D's key as a synonym. Several paths that rewrite or
recompute a key hash did not keep D's hash empty: the merge and restore
rewrites until two earlier fixes, and the identity re-key (`/rekey-identity`,
used by the identity migration) until now. D could then claim P's key again.
On a claim backfill, which claims primary keys first, P's own copy of the key
was then removed as the losing duplicate. Fixed in one place:

- **One rule for the hash.** A rewrite of an entry's primary key hash computes
  it through `wip_auth.composite_key.entry_key_hash`, which keeps a merged-away
  entry's hash empty. The writes outside the rule either give an entry its
  first key — register and reserve set the hash as the entry is built, and
  activation sets it on a reserved entry, which no merge can have touched — or
  clear the field outright: the merge retiring the merged-away entry, and the
  hash repair run by `admin_merged_away_hashes --repair`. A test scans the
  services and the libraries for a literal write of the field — an assignment,
  a copied dict, a `$set`, an `update()` keyword or a `setattr` naming it —
  and fails unless the value clears the field, carries an existing hash over,
  or comes from the rule. A field name held in a variable is invisible to it.
- **Claims follow the merge.** The claim backfill, the claim reconcile and a
  restore's claim rebuild give no primary claim to an entry with `merged_into`,
  whatever its hash says (`claims_primary_key`). An entry whose hash a past
  run stamped back is therefore already inert.
- **A re-key moves the survivor's copy.** When the identity migration re-keys a
  merged-away document, `/rekey-identity` moves P's copy of D's key to the new
  identity hash, with its claim, and updates D's recorded key while leaving its
  hash empty. A restore's identity rehash moves the copy inside the survivor
  entry as the restore writes it, and a merge writes a document's Registry
  entry only where the target does not hold it. A merge into a target that
  holds P leaves the target's copy on D's old key, and counts that entry as a
  clash differing in `synonyms`. Before this, the next
  write of D's identity after a migration computed a key that nothing claimed,
  and created a new document instead of resolving to P.

**Action:** none required. To find, and optionally clear, hashes that earlier
runs left on merged-away entries (they claim nothing either way), run inside
the Registry container `python -m registry.admin_merged_away_hashes`, adding
`--repair` to clear them.
