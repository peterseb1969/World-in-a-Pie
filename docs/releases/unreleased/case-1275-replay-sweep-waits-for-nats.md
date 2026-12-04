---
section: fixes
cases: [1275]
---

### The startup replay-stream sweep waits for NATS

document-store deletes, at startup, the replay streams an earlier run left
behind. On a whole-stack start (a host reboot, `wip-deploy stop` and `start`)
NATS connects after document-store has started, so the sweep found no
connection and did nothing, and those streams stayed for their whole 24-hour
age-out window. The sweep now waits until NATS is connected, then runs, and
logs what it deleted. If a configured NATS has not connected within 60
seconds, it logs once that it is still waiting. A listing that fails partway
logs the failure and sweeps the streams it listed. What the startup line says
beside the count — deletes NATS refused, names it did not reach, an unfinished
listing, and a sweep that starts over after a reconnect — is CASE-1559's entry.
