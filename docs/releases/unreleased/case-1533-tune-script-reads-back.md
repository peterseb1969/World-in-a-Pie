---
section: operational
cases: [1533]
---

### The podman tune script reads back the log level and the journal cap

- **The podman service's log level is read back.** After writing its drop-in, `scripts/podman-machine-tune.sh` asks systemd what `podman.service` now reads. The run used to print "log level: warn" and exit 0 whatever the unit read, and also when no unit took the setting: no system unit, and no user manager reachable from the shell. In those cases it now exits 1 and says why, after the other steps have run.
- **`--journal-max` takes a whole number and one of K, M, G or T** (`512M`, `2G`); anything else, such as `2,048M` or `1.5G`, is refused with exit code 2 before anything runs on the host. After restarting journald, the run checks the cap journald now reads, and fails when a drop-in of higher precedence sets another.

**Action:** none. A run that now fails names what to fix; running the script again is safe.
