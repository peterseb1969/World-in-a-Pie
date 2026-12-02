---
section: operational
cases: [1431]
---

### The podman tune script checks what it measures and what it writes, and the journal needs no cap

- **`--measure` counts the system journal or nothing.** A user in neither the `systemd-journal` nor the `adm` group sees only their own journal entries, and `journalctl` says so only on stderr. `--measure` therefore used to report such a host as quiet, and a `--journal-max` cap sized from that number would have been far too small. It now reads the journal with `sudo` when the user cannot. Without password-free `sudo` it refuses, with exit code 3. A full tune run in that state goes on without its before-count.
- **The containers.conf settings are checked after they are written.** The script asks `podman info` what it now reads for the event logger and the log driver. If podman cannot read the two drop-ins, they are removed again and the run fails, so the host's podman is not left broken. If podman reads other values (a file of higher precedence sets them), the run fails and says so.
- **No journal cap is recommended.** After these settings, the development podman machine writes about 5,300 to 6,100 journal lines per 10 minutes, down from 87,000 to 107,000 before. Its 4 GB default journal holds about 13 days. A cap would only shorten that history: set `--journal-max` only where disk is short.

**Action:** none. Running the script again on a host is safe.
