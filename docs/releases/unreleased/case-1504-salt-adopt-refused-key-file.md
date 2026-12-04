---
section: fixes
cases: [1504]
---

### A salt-adopting restore is refused when the install's key file did not import

A system restore adopts the archive's API-key salt only on a fresh stack. A
stack whose key file was refused, failed, missing or not configured could still
count as fresh: the check read the plaintext records the last good import left
behind, so it treated the install's managed keys as re-hashable while nothing
would be re-hashed — and adopting left those keys unable to authenticate. Such
a stack is now not fresh, and the restore is refused (409 `salt_mismatch`). The
refusal names the kind it found (keys of the stack's own, managed keys the key
file gives by hash only, or no key file imported) and what clears each.

**Action:** before restoring an archive made under another salt onto a stack
that holds only managed keys, make its install key file importable; the restore
also still requires that the file give each managed key by plaintext.
