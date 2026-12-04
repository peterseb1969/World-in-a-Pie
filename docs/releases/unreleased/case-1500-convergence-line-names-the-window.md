---
section: fixes
cases: [1500]
packages: [wip-auth]
---

### The convergence line reports a duplicate window it shortened to the max age

`ensure_stream` raises an existing duplicate window toward what the services ask
for, and shortens it to the declared max age when it is longer, since JetStream
refuses that combination. The "Converged stream …" line only reported the first
of the two, so in the shortening case — where the window did move — it read
"duplicate window: unchanged". It now names the value the stream ends at whenever
the update moved the window, and says "unchanged" only when the window stayed
where it was.

**Action:** none.
