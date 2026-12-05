---
section: fixes
cases: [1576]
---

### A running key-import pass no longer reports a transient "failed"

The salt-freshness check a system restore runs reads the key-file state. A
key-import pass set that state to "failed" before its import ran and to
"imported" only after the import and the provider's alignment finished, so a
restore landing while a pass was still running saw "failed" and was refused
(409 `salt_mismatch`); a retry cleared it. The state now keeps the last
finished pass's verdict while a pass runs. A pass that raises still reports
"failed".
