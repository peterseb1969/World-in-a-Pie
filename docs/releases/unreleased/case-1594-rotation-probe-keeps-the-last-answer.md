---
section: fixes
cases: [1594]
packages: [wip-deploy]
---

### A key rotation the install refused no longer ends as "check not run"

`wip-deploy rotate-key` probes the install's public URL up to thirty times — longer for a declared key, which arrives by the Registry re-importing `api-keys.json` — while restarted services come back. It reported "post-rotation check not run" and exited 0 whenever the *last* attempt failed in the TLS handshake, discarding the answers the earlier attempts got. An install that had already answered 401 to the new key and then tore the connection down mid-handshake on the final attempt was reported as a rotation that merely went unchecked.

The probe now keeps the last answer the install gave, and raises "not run" only when no attempt got an answer at all and the last attempt failed in the TLS handshake. The run above fails the command and names that answer: `the new key is not accepted … (last answer: 401)`. A run in which no attempt ever got an answer and the install tore every connection down mid-handshake still reports not run and exits 0.